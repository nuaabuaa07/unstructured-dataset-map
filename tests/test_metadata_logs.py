from __future__ import annotations

import json
import tempfile
import threading
import unittest
from concurrent.futures import wait
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from app.config import Config
from app.database import Database
from app.llm_groups import request_completion, safe_endpoint
from app.metadata import MetadataCancelled, _token_overflow_summary, enrich_dataset
from app.metadata_profile import build_input_pack
from app.metadata_schema import load_metadata_spec, output_json_schema
from app.services import PlatformService


class MetadataLogTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        root = base / 'datasets'
        data = root / 'corpus'
        data.mkdir(parents=True)
        (data / 'README.md').write_text('Small corpus', encoding='utf-8')
        (data / 'part.jsonl').write_text('{"text":"example"}\n', encoding='utf-8')
        config = Config(base, base / 'db.sqlite3', base / 'users', '127.0.0.1', 8790, 300, 60,
                        65536, 65536, (str(root),), '', '', 30)
        self.service = PlatformService(Database(config.database), config)
        self.user_id = self.service.register('logger', 'strong-password-123')
        self.other_id = self.service.register('other', 'strong-password-123')
        self.service.scan(self.user_id)
        self.dataset_id = next(item['id'] for item in self.service.datasets(self.user_id)
                               if item['name'] == 'corpus')
        group_id = self.service.save_endpoint_group(self.user_id, 'metadata', 'test-model', '',
                                                    ['http://localhost:8000/v1'])
        self.service.save_metadata_options(self.user_id, group_id, False, 'missing')

    def test_logs_are_incremental_and_tenant_scoped(self):
        self.assertEqual(self.service.enqueue_metadata(self.user_id, [self.dataset_id]), 1)
        batch_id = self.service.metadata_progress(self.user_id)['batch_id']
        queued = self.service.metadata_job_logs(self.user_id, batch_id)
        self.assertEqual(len(queued), 1)
        self.assertIn('已入队', queued[0]['message'])
        self.assertEqual(self.service.metadata_job_logs(self.other_id, batch_id), [])
        response = json.dumps({'description': '测试数据集', 'tags': {}, 'tag_details': {}},
                              ensure_ascii=False)
        with patch('app.metadata.group_completion', return_value=(response, 'test-model')), \
             self.assertLogs('atlas.diagnostics', level='INFO') as progress_logs:
            self.service.process_one_metadata_job()
        progress_text = '\n'.join(progress_logs.output)
        self.assertIn('元数据阶段进度', progress_text)
        self.assertIn('stage_index=4/5', progress_text)
        self.assertIn('remaining_stages=', progress_text)
        self.assertIn('batch_percent=100.0%', progress_text)
        later = self.service.metadata_job_logs(self.user_id, batch_id, after_id=queued[0]['id'])
        self.assertTrue(any('提示词已构建' in entry['message'] for entry in later))
        self.assertTrue(any('结果已保存' in entry['message'] for entry in later))
        self.assertEqual(later[-1]['message'], '任务完成')

    def test_failure_is_logged_without_leaking_url_credentials(self):
        self.assertEqual(safe_endpoint('https://secret@example.com:9443/v1?token=hidden'),
                         'https://example.com:9443')
        error = HTTPError('https://example.com', 400, 'Bad Request', {},
                          BytesIO(b'{"error":{"message":"invalid secret-key"}}'))
        with patch('app.llm_groups.urlopen', side_effect=error):
            with self.assertRaisesRegex(RuntimeError, 'Endpoint HTTP 400') as raised:
                request_completion('https://example.com/v1', 'test-model', 'secret-key',
                                   [{'role': 'user', 'content': 'hello'}], 5)
        self.assertNotIn('secret-key', str(raised.exception))

    def test_http_response_logs_finish_reason_usage_and_reasoning_shape(self):
        reply = json.dumps({'choices': [{'finish_reason': 'length',
                                         'message': {'content': '{"description":',
                                                     'reasoning_content': 'internal thinking'}}],
                            'usage': {'prompt_tokens': 3000, 'completion_tokens': 512,
                                      'total_tokens': 3512}}, ensure_ascii=False).encode('utf-8')
        events = []
        with patch('app.llm_groups.urlopen', side_effect=lambda *args, **kwargs: BytesIO(reply)):
            content = request_completion('https://example.com/v1', 'test-model', 'secret-key',
                                         [{'role': 'user', 'content': 'hello'}], 5,
                                         debug=lambda level, message: events.append(message))
        self.assertEqual(content, '{"description":')
        summary = next(message for message in events if '模型响应摘要' in message)
        self.assertIn('finish_reason=length', summary)
        self.assertIn('prompt_tokens=3000', summary)
        self.assertIn('completion_tokens=512', summary)
        self.assertIn('reasoning长度=17', summary)
        self.assertTrue(any('因长度限制被截断' in message for message in events))
        self.assertNotIn('internal thinking', summary)
        self.assertNotIn('secret-key', summary)

    def test_metadata_uses_json_schema_only_for_final_summary(self):
        response = json.dumps({'description': '测试数据集', 'tags': {}, 'tag_details': {}},
                              ensure_ascii=False)
        with patch('app.metadata.group_completion', return_value=(response, 'test-model')) as completion:
            self.service.enqueue_metadata(self.user_id, [self.dataset_id])
            self.service.process_one_metadata_job()
        schema, _ = load_metadata_spec(self.service.config)
        final_calls = [call for call in completion.call_args_list
                       if call.kwargs.get('response_format')]
        self.assertEqual(len(final_calls), 1)
        self.assertEqual(final_calls[0].kwargs['response_format'], {
            'type': 'json_schema',
            'json_schema': {'name': 'dataset_metadata', 'schema': output_json_schema(schema)},
        })
        self.assertTrue(all(call.kwargs.get('response_format') is None
                            for call in completion.call_args_list if call not in final_calls))

    def test_request_completion_sends_response_format(self):
        captured = []
        reply = json.dumps({'choices': [{'finish_reason': 'stop',
                                         'message': {'content': '{}'}}]}).encode('utf-8')

        def answer(request, **kwargs):
            captured.append(json.loads(request.data))
            return BytesIO(reply)

        response_format = {'type': 'json_schema', 'json_schema': {
            'name': 'test', 'schema': {'type': 'object', 'additionalProperties': False}}}
        with patch('app.llm_groups.urlopen', side_effect=answer):
            request_completion('https://example.com/v1', 'test-model', '',
                               [{'role': 'user', 'content': 'test'}], 5,
                               response_format=response_format)
        self.assertEqual(captured[0]['response_format'], response_format)

    def test_running_job_over_five_minutes_retries_once_then_fails(self):
        self.service.enqueue_metadata(self.user_id, [self.dataset_id])
        job = self.service.db.one('SELECT id,batch_id FROM metadata_jobs WHERE user_id=?',
                                  (self.user_id,))
        self.assertEqual(self.service._expire_metadata_jobs(), set())
        with self.service.db.connect() as conn:
            conn.execute("""UPDATE metadata_jobs SET status='running',
                started_at=datetime('now','-6 minutes') WHERE id=?""", (job['id'],))
        self.assertEqual(self.service._expire_metadata_jobs(), {(job['id'], 0)})
        first = self.service.db.one('SELECT status,retry_count,started_at FROM metadata_jobs WHERE id=?',
                                    (job['id'],))
        self.assertEqual((first['status'], first['retry_count'], first['started_at']),
                         ('pending', 1, None))
        self.assertEqual(self.service.db.one('SELECT remaining FROM metadata_batches WHERE id=?',
                                             (job['batch_id'],))['remaining'], 1)
        with self.service.db.connect() as conn:
            conn.execute("""UPDATE metadata_jobs SET status='running',
                started_at=datetime('now','-6 minutes') WHERE id=?""", (job['id'],))
        self.assertEqual(self.service._expire_metadata_jobs(), {(job['id'], 1)})
        final = self.service.db.one('SELECT status,error FROM metadata_jobs WHERE id=?', (job['id'],))
        self.assertEqual(final['status'], 'failed')
        self.assertIn('5 分钟', final['error'])
        self.assertEqual(self.service.db.one('SELECT remaining FROM metadata_batches WHERE id=?',
                                             (job['batch_id'],))['remaining'], 0)
        self.assertEqual(len(self.service.report_list(self.user_id, 'metadata')['items']), 1)

    def test_dispatcher_restarts_timed_out_attempt(self):
        self.service.enqueue_metadata(self.user_id, [self.dataset_id])
        with self.service.db.connect() as conn:
            job = conn.execute('SELECT id FROM metadata_jobs WHERE user_id=?',
                               (self.user_id,)).fetchone()
            conn.execute("""UPDATE metadata_jobs SET status='running',
                started_at=datetime('now','-6 minutes') WHERE id=?""", (job['id'],))
        with patch('app.metadata.enrich_dataset', return_value={'skipped': False}):
            self.assertEqual(self.service.dispatch_metadata_jobs(), 1)
            done, pending = wait(list(self.service._metadata_active), timeout=5)
        self.assertFalse(pending)
        self.assertEqual(len(done), 1)
        current = self.service.db.one('SELECT status,retry_count FROM metadata_jobs WHERE id=?',
                                      (job['id'],))
        self.assertEqual((current['status'], current['retry_count']), ('done', 1))

    def test_timed_out_termination_is_not_retried(self):
        self.service.enqueue_metadata(self.user_id, [self.dataset_id])
        with self.service.db.connect() as conn:
            job = conn.execute('SELECT id,batch_id FROM metadata_jobs WHERE user_id=?',
                               (self.user_id,)).fetchone()
            conn.execute("""UPDATE metadata_jobs SET status='running',
                started_at=datetime('now','-6 minutes'),stop_action='terminate',cancel_requested=1
                WHERE id=?""", (job['id'],))
        self.service._expire_metadata_jobs()
        current = self.service.db.one('SELECT status,retry_count FROM metadata_jobs WHERE id=?',
                                      (job['id'],))
        self.assertEqual((current['status'], current['retry_count']), ('terminated', 0))
        self.assertEqual(self.service.db.one('SELECT remaining FROM metadata_batches WHERE id=?',
                                             (job['batch_id'],))['remaining'], 0)

    def test_timed_out_worker_cannot_finish_requeued_attempt(self):
        self.service.enqueue_metadata(self.user_id, [self.dataset_id])
        with self.service.db.connect() as conn:
            job = dict(conn.execute('SELECT * FROM metadata_jobs WHERE user_id=?',
                                    (self.user_id,)).fetchone())
            conn.execute("""UPDATE metadata_jobs SET status='running',
                started_at=datetime('now','-6 minutes') WHERE id=?""", (job['id'],))
        entered, release = threading.Event(), threading.Event()

        def slow_generation(*args, **kwargs):
            entered.set()
            release.wait(timeout=5)

        with patch('app.metadata.enrich_dataset', side_effect=slow_generation):
            worker = threading.Thread(target=self.service._process_metadata_job, args=(job,))
            worker.start()
            try:
                self.assertTrue(entered.wait(timeout=5))
                self.service._expire_metadata_jobs()
            finally:
                release.set()
                worker.join(timeout=5)
        current = self.service.db.one('SELECT status,retry_count FROM metadata_jobs WHERE id=?',
                                      (job['id'],))
        self.assertEqual((current['status'], current['retry_count']), ('pending', 1))

    def test_old_attempt_cannot_save_after_retry_started(self):
        self.service.enqueue_metadata(self.user_id, [self.dataset_id])
        with self.service.db.connect() as conn:
            job = conn.execute('SELECT id FROM metadata_jobs WHERE user_id=?',
                               (self.user_id,)).fetchone()
            conn.execute("""UPDATE metadata_jobs SET status='running',retry_count=1,
                started_at=CURRENT_TIMESTAMP WHERE id=?""", (job['id'],))
        response = json.dumps({'description': '测试数据集', 'tags': {}, 'tag_details': {}},
                              ensure_ascii=False)
        with patch('app.metadata.group_completion', return_value=(response, 'test-model')), \
             patch('app.metadata.search_public_sources', return_value=[]):
            with self.assertRaisesRegex(MetadataCancelled, '旧尝试'):
                enrich_dataset(self.service.db, self.service.config, self.user_id,
                               self.dataset_id, job_id=job['id'], job_retry_count=0,
                               cancelled=lambda: False)
        self.assertEqual(self.service.db.one('SELECT COUNT(*) AS n FROM metadata_runs')['n'], 0)

    def test_malformed_http_envelope_has_bounded_diagnostic(self):
        events = []
        reply = json.dumps({'error': 'upstream unavailable'}).encode('utf-8')
        with patch('app.llm_groups.urlopen', side_effect=lambda *args, **kwargs: BytesIO(reply)):
            with self.assertRaisesRegex(RuntimeError, '缺少非空 choices 数组'):
                request_completion('https://example.com/v1', 'test-model', 'secret-key',
                                   [{'role': 'user', 'content': 'hello'}], 5,
                                   debug=lambda level, message: events.append(message))
        self.assertTrue(any('HTTP 响应结构异常' in message for message in events))
        self.assertNotIn('upstream unavailable', '\n'.join(events))

    def test_invalid_model_json_logs_position_and_bounded_redacted_fragments(self):
        self.service.enqueue_metadata(self.user_id, [self.dataset_id])
        batch_id = self.service.metadata_progress(self.user_id)['batch_id']
        invalid = '{"description":"sk-abcdefghijk","tags":'
        with patch('app.metadata.group_completion', return_value=(invalid, 'test-model')):
            self.service.process_one_metadata_job()
        messages = [entry['message'] for entry in self.service.metadata_job_logs(self.user_id, batch_id)]
        failure = next(message for message in messages if '响应解析或校验失败' in message)
        self.assertIn('JSON错误=', failure)
        self.assertIn('字符 ', failure)
        self.assertIn('SHA256', failure)
        self.assertIn('开头=', failure)
        self.assertNotIn('sk-abcdefghijk', failure)
        self.assertEqual(self.service.metadata_progress(self.user_id)['failed'], 1)

    def test_invalid_schema_retries_with_new_sampling_seed(self):
        self.service.enqueue_metadata(self.user_id, [self.dataset_id])
        batch_id = self.service.metadata_progress(self.user_id)['batch_id']
        malformed = json.dumps({
            'description': '简短介绍', 'tags': {},
            'tag_details': {'training_stage': [{
                'value': '预训练', 'confidence': 0.8, 'sources': ['samples'],
                'evidence': '应为数组', 'inherited': False}]},
        }, ensure_ascii=False)
        valid = json.dumps({'description': '简短介绍', 'tags': {}, 'tag_details': {}},
                           ensure_ascii=False)
        with patch('app.metadata.build_input_pack', wraps=build_input_pack) as build, \
             patch('app.metadata.group_completion', side_effect=[
                 (malformed, 'test-model'), (valid, 'test-model'), (valid, 'test-model')]) as completion:
            self.service.process_one_metadata_job()
        self.assertEqual(self.service.metadata_progress(self.user_id)['done'], 1)
        self.assertGreaterEqual(len(build.call_args_list), 2)
        self.assertNotEqual(build.call_args_list[0].kwargs['seed'],
                            build.call_args_list[1].kwargs['seed'])
        self.assertIn('evidence 和 sources 必须是字符串数组',
                      completion.call_args_list[1].args[4][0]['content'])
        messages = [entry['message'] for entry in self.service.metadata_job_logs(self.user_id, batch_id)]
        self.assertTrue(any('首次响应解析或校验失败' in message for message in messages))
        self.assertTrue(any('格式重试成功' in message for message in messages))

    def test_no_evidence_log_contains_dataset_path_and_candidate_counts(self):
        self.service.enqueue_metadata(self.user_id, [self.dataset_id])
        dataset_path = self.service.dataset(self.user_id, self.dataset_id)['path']

        def empty_pack(*args, **kwargs):
            pack = build_input_pack(*args, **kwargs)
            pack['readme_context'] = []
            pack['sample_context'] = []
            return pack

        with patch('app.metadata.build_input_pack', side_effect=empty_pack), \
             patch('app.metadata.search_public_sources', return_value=[]), \
             patch('app.metadata.diagnostic_logger.warning') as warning:
            self.service.process_one_metadata_job()
        self.assertEqual(self.service.metadata_progress(self.user_id)['failed'], 1)
        no_evidence = next(call for call in warning.call_args_list
                           if '元数据无可用证据' in call.args[0])
        self.assertIn(dataset_path, repr(no_evidence.args))
        self.assertIn('sample_candidates=%s', no_evidence.args[0])

    def test_structure_only_directory_does_not_fail_as_no_evidence(self):
        dataset = self.service.dataset(self.user_id, self.dataset_id)
        Path(dataset['readme_path']).unlink()
        with self.service.db.connect() as conn:
            conn.execute('UPDATE datasets SET readme_path=NULL,sample_paths=? WHERE id=?',
                         ('[]', self.dataset_id))
        self.service.enqueue_metadata(self.user_id, [self.dataset_id])
        batch_id = self.service.metadata_progress(self.user_id)['batch_id']
        response = json.dumps({'description': '仅观察到 JSONL 文件；内容待核实。',
                               'tags': {}, 'tag_details': {}}, ensure_ascii=False)
        with (patch('app.metadata_profile.sample_file', return_value=([], '暂不能读取')),
              patch('app.metadata.search_public_sources', return_value=[]),
              patch('app.metadata.group_completion', return_value=(response, 'test-model'))):
            self.service.process_one_metadata_job()
        self.assertEqual(self.service.metadata_progress(self.user_id)['done'], 1)
        logs = self.service.metadata_job_logs(self.user_id, batch_id)
        self.assertTrue(any('仅依据文件结构做保守识别' in row['message'] for row in logs))

    def test_failed_job_keeps_diagnostic_timeline(self):
        self.service.enqueue_metadata(self.user_id, [self.dataset_id])
        batch_id = self.service.metadata_progress(self.user_id)['batch_id']
        with patch('app.metadata.group_completion', side_effect=RuntimeError('connection refused')):
            self.service.process_one_metadata_job()
        logs = self.service.metadata_job_logs(self.user_id, batch_id)
        self.assertTrue(any('任务异常' in entry['message'] and 'connection refused' in entry['message']
                            for entry in logs))
        self.assertEqual(logs[-1]['message'], '任务失败')
        self.assertEqual(self.service.metadata_progress(self.user_id)['failed'], 1)

    def test_token_overflow_log_identifies_dataset_stage_and_excess(self):
        self.service.enqueue_metadata(self.user_id, [self.dataset_id])
        batch_id = self.service.metadata_progress(self.user_id)['batch_id']
        error = ("This model's maximum context length is 8192 tokens. However, you requested "
                 '0 output tokens and your prompt contains at least 8193 input tokens, '
                 'for a total of at least 8193 tokens.')

        def failed(*args, **kwargs):
            kwargs['trace']('error', f'Endpoint 调用失败：http://example.test · Endpoint HTTP 400: {error}')
            raise RuntimeError(f'组内所有 Endpoint 请求失败：Endpoint HTTP 400: {error}')

        with patch('app.metadata.group_completion', side_effect=failed):
            self.service.process_one_metadata_job()
        messages = [entry['message'] for entry in self.service.metadata_job_logs(self.user_id, batch_id)]
        overflow = [message for message in messages if 'token 超限：' in message]
        self.assertGreaterEqual(len(overflow), 2)  # Original call and smaller-prompt retry.
        self.assertIn('数据集 corpus (ID ', overflow[0])
        self.assertIn('步骤 最终元数据汇总', overflow[0])
        self.assertIn('模型上限 8192 token', overflow[0])
        self.assertIn('输入至少 8193 token', overflow[0])
        self.assertIn('至少超出 1 token', overflow[0])
        self.assertIn('步骤 最终元数据汇总（缩小提示词重试）', overflow[-1])

    def test_token_overflow_parser_does_not_claim_exactness_without_endpoint_counts(self):
        summary = _token_overflow_summary('maximum context length is 8192 tokens',
                                          [{'role': 'user', 'content': 'hello'}])
        self.assertIn('模型上限 8192 token', summary)
        self.assertIn('超出量无法精确计算', summary)

    def test_evidence_batch_overflow_names_batch_and_dataset(self):
        readme = Path(self.service.dataset(self.user_id, self.dataset_id)['path']) / 'README.md'
        readme.write_text('这是一个训练数据集的长说明。' * 500, encoding='utf-8')
        self.service.enqueue_metadata(self.user_id, [self.dataset_id])
        batch_id = self.service.metadata_progress(self.user_id)['batch_id']
        error = 'maximum context length is 8192 tokens; prompt has 9000 tokens'

        def failed(*args, **kwargs):
            raise RuntimeError(error)

        with patch('app.metadata.group_completion', side_effect=failed):
            self.service.process_one_metadata_job()
        messages = [entry['message'] for entry in self.service.metadata_job_logs(self.user_id, batch_id)]
        self.assertTrue(any('数据集 corpus' in message and '步骤 证据分批 1/' in message
                            and '超出 808 token' in message for message in messages))

    def test_detailed_introduction_overflow_is_logged_even_when_first_pass_succeeds(self):
        self.service.enqueue_metadata(self.user_id, [self.dataset_id])
        batch_id = self.service.metadata_progress(self.user_id)['batch_id']
        first = json.dumps({'description': '简短介绍', 'tags': {}, 'tag_details': {}}, ensure_ascii=False)
        calls = 0

        def complete(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                return first, 'test-model'
            raise RuntimeError('maximum context length is 8192 tokens; prompt has 8200 tokens')

        with patch('app.metadata.group_completion', side_effect=complete):
            self.service.process_one_metadata_job()
        messages = [entry['message'] for entry in self.service.metadata_job_logs(self.user_id, batch_id)]
        self.assertTrue(any('数据集 corpus' in message and '步骤 详细智能介绍' in message
                            and '超出 8 token' in message for message in messages))
        self.assertEqual(self.service.metadata_progress(self.user_id)['done'], 1)

    def test_http_phase_logs_are_tied_to_metadata_job_and_request(self):
        self.service.enqueue_metadata(self.user_id, [self.dataset_id])
        batch_id = self.service.metadata_progress(self.user_id)['batch_id']
        content = json.dumps({'description': '简短介绍', 'tags': {}, 'tag_details': {}}, ensure_ascii=False)
        reply = json.dumps({'choices': [{'message': {'content': content}}]},
                           ensure_ascii=False).encode('utf-8')
        with patch('app.llm_groups.urlopen', side_effect=lambda *args, **kwargs: BytesIO(reply)):
            self.service.process_one_metadata_job()
        logs = self.service.metadata_job_logs(self.user_id, batch_id)
        messages = [entry['message'] for entry in logs]
        self.assertTrue(any('步骤 最终元数据汇总' in message and '请求 ' in message
                            and 'HTTP 请求开始' in message for message in messages))
        self.assertTrue(any('HTTP 响应头已到达' in message for message in messages))
        self.assertTrue(any('HTTP 响应体读取完成' in message for message in messages))
        self.assertEqual(self.service.metadata_progress(self.user_id)['done'], 1)


if __name__ == '__main__':
    unittest.main()
