from __future__ import annotations

import asyncio
import unittest
import json
import logging
import os
import sys
import tempfile
from concurrent.futures import Future
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import zstandard as zstd
from jsonschema import Draft202012Validator

from app.config import Config
from app.database import Database
from app.diagnostics import logger as diagnostic_logger
from app.llm_groups import group_completion
from app.propella_quality import (MULTI_PROPERTIES, PROPERTIES, PROPELLA_JSON_SCHEMA,
                                  PROPELLA_SYSTEM_PROMPT,
                                  _annotation_messages, _retryable_failure, _truncate_document,
                                  annotate_dataset,
                                  bottom_k_references,
                                  file_prefix_plan, prefix_documents, selected_documents)
from app.quality_recognition import (quality_dataset_label, quality_dataset_options,
                                     quality_target_summary, propella_chart_options,
                                     PROPELLA_VALUE_LABELS)
from app.services import PlatformService


class QualityRecognitionScaffoldTests(unittest.TestCase):
    def test_document_truncation_prefers_nearby_sentence_end(self):
        source = '甲' * 90 + '。' + '乙' * 100
        shortened = _truncate_document(source, 330)
        self.assertEqual(shortened, '甲' * 90 + '。')
        self.assertLessEqual(len(shortened.encode('utf-8')), 330)
        self.assertEqual(_truncate_document('短句。', 330), '短句。')

    def test_document_truncation_hard_cuts_when_no_sentence_end_nearby(self):
        shortened = _truncate_document('甲' * 500, 300)
        self.assertEqual(len(shortened.encode('utf-8')), 300)

    def test_observed_four_b_response_matches_local_schema(self):
        observed = {
            'content_integrity': 'complete', 'content_ratio': 'complete_content',
            'content_length': 'minimal',
            'one_sentence_description': 'Introduction to a Python tutorial for reading and parsing JSONL files to count language frequencies.',
            'content_type': ['instructional', 'technical_documentation'],
            'business_sector': ['technology_software'], 'technical_content': ['code_heavy'],
            'information_density': 'dense', 'content_quality': 'good',
            'audience_level': 'beginner', 'commercial_bias': 'none',
            'time_sensitivity': 'slowly_changing', 'content_safety': 'safe',
            'educational_value': 'basic', 'reasoning_indicators': 'minimal',
            'pii_presence': 'no_pii', 'regional_relevance': ['culturally_neutral'],
            'country_relevance': ['none'],
        }
        Draft202012Validator(PROPELLA_JSON_SCHEMA).validate(observed)
        self.assertEqual(len(observed), 18)

    def test_dataset_labels_are_compact_and_include_disambiguating_fields(self):
        item = {'id': 7, 'name': 'fineweb', 'name_zh': '网页语料',
                'path': '/datasets/fineweb', 'level': 2}
        self.assertEqual(
            quality_dataset_label(item),
            'L2 · fineweb / 网页语料 · /datasets/fineweb',
        )
        self.assertEqual(quality_dataset_options([item]), {
            7: 'L2 · fineweb / 网页语料 · /datasets/fineweb',
        })

    def test_target_summary_handles_all_and_deduplicates_selected_ids(self):
        self.assertEqual(quality_target_summary('all', 1234, []),
                         '当前账号有 1,234 个叶子数据集符合直接识别条件。')
        self.assertEqual(quality_target_summary('selected', 1234, [3, 3, 8]),
                         '已选择 2 个数据集。')
        self.assertEqual(quality_target_summary('selected', 1234, []), '尚未选择数据集。')
        with self.assertRaisesRegex(ValueError, '范围无效'):
            quality_target_summary('invalid', 0, [])

    def test_chart_orders_values_and_limits_categories(self):
        options = propella_chart_options('content_quality', {'good': 8, 'poor': 2})
        self.assertEqual(options['title']['text'], '内容质量')
        self.assertEqual(options['yAxis']['data'], ['较差', '良好'])
        self.assertIn('poor', options['yAxis']['axisLabel'][':formatter'])
        self.assertEqual([item['value'] for item in options['series'][0]['data']], [2, 8])

    def test_all_propella_enumerations_have_chinese_labels(self):
        for dimension, values in PROPERTIES.items():
            if values:
                self.assertFalse(set(values) - set(PROPELLA_VALUE_LABELS[dimension]), dimension)

    def test_propella_debug_logger_writes_to_stdout(self):
        self.assertLessEqual(diagnostic_logger.getEffectiveLevel(), logging.DEBUG)
        self.assertTrue(any(getattr(handler, 'stream', None) is sys.stdout
                            for handler in diagnostic_logger.handlers))

    def test_retry_skips_permanent_http_errors(self):
        self.assertFalse(_retryable_failure(RuntimeError(
            '组内所有 Endpoint 请求失败：Endpoint HTTP 401: invalid key')))
        self.assertTrue(_retryable_failure(RuntimeError(
            '组内所有 Endpoint 请求失败：Endpoint HTTP 503: unavailable')))


class QualityRecognitionIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.root = base / 'datasets'
        self.root.mkdir()
        artifacts = base / 'artifacts'
        artifacts.mkdir()
        self.config = Config(base, base / 'db.sqlite3', artifacts, '127.0.0.1', 8790,
                             300, 60, 65536, 65536, (str(self.root),), '', '', 30)
        self.service = PlatformService(Database(self.config.database), self.config)
        self.user_id = self.service.register('quality_user', 'strong-password')
        self.root_id = self.service.roots(self.user_id)[0]['id']

    def _dataset(self, path: Path, name: str, level: int, parent_id: int | None,
                 direct_files: int, direct_data_files: int) -> int:
        path.mkdir(parents=True, exist_ok=True)
        with self.service.db.connect() as conn:
            return conn.execute('''INSERT INTO catalog_datasets(
                user_id,root_id,path,name,parent_id,level,direct_files,direct_data_files,
                file_count,data_file_count)
                VALUES(?,?,?,?,?,?,?,?,?,?)''',
                (self.user_id, self.root_id, str(path.resolve()), name, parent_id, level,
                 direct_files, direct_data_files, direct_files, direct_data_files)).lastrowid

    @staticmethod
    def _valid_annotation() -> dict:
        return {
            name: ('test document' if name == 'one_sentence_description' else
                   ['none'] if name == 'country_relevance' else
                   [values[0]] if name in MULTI_PROPERTIES else values[0])
            for name, values in PROPERTIES.items()
        }

    def test_propella_endpoint_request_matches_verified_curl_shape(self):
        group_id = self.service.save_endpoint_group(
            self.user_id, 'propella-curl', 'propella-1-4b', '',
            ['http://localhost:8000/v1/chat/completions'])
        requests = []
        response_summaries = []

        def answer(request, **_kwargs):
            requests.append(json.loads(request.data))
            return BytesIO(json.dumps({'choices': [{'finish_reason': 'stop', 'message': {
                'content': '{"content_quality":"good"}',
            }}]}).encode('utf-8'))

        with patch('app.llm_groups.urlopen', side_effect=answer):
            content, model = group_completion(
                self.service.db, self.config, self.user_id, group_id,
                _annotation_messages('中文测试文档'), max_tokens=1200,
                response_info=response_summaries.append)
        self.assertEqual(model, 'propella-1-4b')
        self.assertEqual(json.loads(content), {'content_quality': 'good'})
        self.assertEqual(requests[0]['model'], 'propella-1-4b')
        self.assertEqual(requests[0]['temperature'], 0)
        self.assertEqual(requests[0]['max_tokens'], 1200)
        self.assertEqual(requests[0]['messages'][0]['content'], PROPELLA_SYSTEM_PROMPT)
        self.assertNotIn('response_format', requests[0])
        self.assertEqual(response_summaries[0]['endpoint'], 'http://localhost:8000')
        self.assertEqual(response_summaries[0]['finish_reason'], 'stop')
        self.assertGreater(response_summaries[0]['content_chars'], 0)
        self.assertNotIn('content', response_summaries[0])

    def test_only_pure_leaf_datasets_are_direct_targets_and_parent_is_aggregated(self):
        parent_id = self._dataset(self.root / 'parent', 'parent', 1, None, 0, 0)
        pure_id = self._dataset(self.root / 'parent' / 'pure', 'pure', 2, parent_id, 1, 1)
        self._dataset(self.root / 'parent' / 'mixed', 'mixed', 2, parent_id, 2, 1)
        eligible = self.service.quality_eligible_datasets(self.user_id)
        self.assertEqual([item['id'] for item in eligible], [pure_id])
        self.assertEqual([item['id'] for item in self.service._quality_targets(
            self.user_id, [parent_id])], [pure_id])

        asset = Path(self.temp.name) / 'asset.jsonl.zst'
        asset.write_bytes(b'asset')
        self.service._save_propella_result({
            'user_id': self.user_id, 'dataset_id': pure_id, 'endpoint_group_id': 9,
        }, {
            'model_name': 'propella-test', 'sample_size': 10, 'source_records': 20,
            'valid_annotations': 9, 'failed_annotations': 1,
            'stats': {'counts': {'content_quality': {'good': 7, 'poor': 2}},
                      'description_examples': ['example']},
            'asset_path': str(asset),
        })
        parent = self.service.propella_quality_result(self.user_id, parent_id)
        self.assertEqual(parent['result_kind'], 'aggregate')
        self.assertEqual(parent['covered_children'], 1)
        self.assertEqual(parent['total_children'], 2)
        self.assertEqual(parent['stats']['counts']['content_quality'], {'good': 7, 'poor': 2})

    def test_enqueue_expands_parent_and_exposes_progress(self):
        parent_id = self._dataset(self.root / 'batch-parent', 'batch-parent', 1, None, 0, 0)
        leaf_id = self._dataset(self.root / 'batch-parent' / 'leaf', 'leaf', 2, parent_id, 1, 1)
        group_id = self.service.save_endpoint_group(
            self.user_id, 'propella', 'ellamind/propella-1-4b', '',
            ['http://localhost:8000/v1/chat/completions'])
        report = self.service.enqueue_propella_quality(self.user_id, group_id, [parent_id])
        self.assertEqual(report['queued'], 1)
        progress = self.service.quality_progress(self.user_id)
        self.assertEqual(progress['total'], 1)
        self.assertEqual(progress['pending'], 1)
        self.assertEqual(progress['jobs'][0]['dataset_id'], leaf_id)
        self.assertEqual(progress['jobs'][0]['llm_concurrency'], 1)
        self.assertEqual(progress['jobs'][0]['sample_limit'], 100_000)
        self.assertEqual(progress['jobs'][0]['sampling_method'], 'file_prefix')

    def test_detail_priority_job_runs_before_existing_pending_job(self):
        first = self._dataset(self.root / 'first-leaf', 'first-leaf', 2, None, 1, 1)
        urgent = self._dataset(self.root / 'urgent-leaf', 'urgent-leaf', 2, None, 1, 1)
        group_id = self.service.save_endpoint_group(
            self.user_id, 'priority-propella', 'propella-1-4b', '',
            ['http://localhost:8000/v1/chat/completions'])
        self.service.enqueue_propella_quality(self.user_id, group_id, [first])
        self.service.enqueue_propella_quality(self.user_id, group_id, [urgent], front=True)
        with patch.object(self.service._quality_executor, 'submit', return_value=Future()):
            self.assertEqual(self.service.dispatch_quality_jobs(), 1)
        running = self.service.db.one('''SELECT dataset_id FROM quality_jobs
            WHERE user_id=? AND status='running' ''', (self.user_id,))
        self.assertEqual(running['dataset_id'], urgent)
        self.assertEqual(self.service.db.one('SELECT status FROM quality_jobs WHERE dataset_id=?',
                                              (first,))['status'], 'pending')

    def test_enqueue_saves_sampling_configuration_per_job(self):
        leaf_id = self._dataset(self.root / 'sampling-leaf', 'sampling-leaf', 2, None, 1, 1)
        group_id = self.service.save_endpoint_group(
            self.user_id, 'sampling-propella', 'propella-1-4b', '',
            ['http://localhost:8000/v1/chat/completions'])
        with self.assertRaisesRegex(ValueError, '不支持的质量识别抽样方法'):
            self.service.enqueue_propella_quality(
                self.user_id, group_id, [leaf_id], sampling_method='unknown')
        with self.assertRaisesRegex(ValueError, '至少为 1'):
            self.service.enqueue_propella_quality(
                self.user_id, group_id, [leaf_id], sample_limit=0)
        report = self.service.enqueue_propella_quality(
            self.user_id, group_id, [leaf_id], sample_limit=700,
            sampling_method='bottom_k')
        job = self.service.db.one(
            'SELECT sample_limit,sampling_method FROM quality_jobs WHERE batch_id=?',
            (report['batch_id'],))
        self.assertEqual((job['sample_limit'], job['sampling_method']), (700, 'bottom_k'))

    def test_propella_form_configuration_is_saved_per_user_without_submitting(self):
        group_id = self.service.save_endpoint_group(
            self.user_id, 'saved-config-propella', 'propella-1-4b', '',
            ['http://localhost:8000/v1/chat/completions'])
        self.assertEqual(self.service.propella_recognition_config(self.user_id), {})
        saved = self.service.save_propella_recognition_config(
            self.user_id, group_id=group_id, concurrency=1, sample_limit=25_000,
            sampling_method='bottom_k', skip_recognized=False)
        self.assertEqual(set(saved), {'group_id', 'concurrency', 'sample_limit',
                                      'sampling_method', 'skip_recognized',
                                      'skip_blacklist', 'auto_blacklist'})
        self.assertEqual(self.service.propella_recognition_config(self.user_id), saved)
        self.assertEqual(self.service.db.one(
            'SELECT COUNT(*) AS n FROM quality_jobs WHERE user_id=?',
            (self.user_id,))['n'], 0)

        another_user = self.service.register('quality_other', 'strong-password')
        self.assertEqual(self.service.propella_recognition_config(another_user), {})
        legacy = {**saved, 'scope': 'selected', 'dataset_ids': [123, 456]}
        with self.service.db.connect() as conn:
            conn.execute('UPDATE user_settings SET propella_config_json=? WHERE user_id=?',
                         (json.dumps(legacy), self.user_id))
        self.assertEqual(self.service.propella_recognition_config(self.user_id), saved)
        Database(self.config.database)  # Startup migration removes legacy selections on disk.
        raw = self.service.db.one('SELECT propella_config_json FROM user_settings WHERE user_id=?',
                                  (self.user_id,))['propella_config_json']
        self.assertEqual(json.loads(raw), saved)

    def test_quality_blacklist_after_three_failures_and_skip_option(self):
        dataset_id = self._dataset(self.root / 'bad-quality', 'bad-quality', 2, None, 1, 1)
        group_id = self.service.save_endpoint_group(
            self.user_id, 'blacklist-quality', 'quality-model', '',
            ['http://localhost:8000/v1/chat/completions'])
        for attempt in range(3):
            report = self.service.enqueue_propella_quality(
                self.user_id, group_id, [dataset_id], auto_blacklist=True)
            job = dict(self.service.db.one('SELECT * FROM quality_jobs WHERE batch_id=?',
                                           (report['batch_id'],)))
            with self.service.db.connect() as conn:
                conn.execute("UPDATE quality_jobs SET status='running' WHERE id=?", (job['id'],))
            with patch('app.propella_quality.annotate_dataset',
                       side_effect=RuntimeError('test quality failure')):
                self.service._process_quality_job(job)
            self.assertEqual(self.service.quality_blacklist_preview(self.user_id)['total'],
                             int(attempt == 2))
        preview = self.service.quality_blacklist_preview(self.user_id)
        self.assertEqual(preview['items'][0]['failure_count'], 3)
        other_user = self.service.register('blacklist_other', 'strong-password')
        self.assertEqual(self.service.quality_blacklist_preview(other_user)['total'], 0)
        skipped = self.service.enqueue_propella_quality(
            self.user_id, group_id, [dataset_id], skip_blacklist=True)
        self.assertEqual((skipped['queued'], skipped['skipped_blacklist']), (0, 1))
        allowed = self.service.enqueue_propella_quality(
            self.user_id, group_id, [dataset_id], skip_blacklist=False)
        self.assertEqual(allowed['queued'], 1)

    def test_enqueue_can_skip_datasets_with_saved_propella_results(self):
        recognized_id = self._dataset(self.root / 'recognized-leaf', 'recognized-leaf',
                                      2, None, 1, 1)
        new_id = self._dataset(self.root / 'new-leaf', 'new-leaf', 2, None, 1, 1)
        group_id = self.service.save_endpoint_group(
            self.user_id, 'propella-skip', 'propella-1-4b', '',
            ['http://localhost:8000/v1/chat/completions'])
        asset = self.root / 'recognized-asset.zst'
        asset.write_bytes(b'asset')
        self.service._save_propella_result({
            'user_id': self.user_id, 'dataset_id': recognized_id,
            'endpoint_group_id': group_id,
        }, {
            'model_name': 'propella-1-4b', 'sample_size': 1, 'source_records': 10,
            'valid_annotations': 1, 'failed_annotations': 0,
            'stats': {'counts': {}, 'description_examples': []}, 'asset_path': str(asset),
        })
        report = self.service.enqueue_propella_quality(
            self.user_id, group_id, [recognized_id, new_id], skip_recognized=True)
        self.assertEqual(report['queued'], 1)
        self.assertEqual(report['skipped_recognized'], 1)
        self.assertEqual(self.service.quality_progress(self.user_id)['jobs'][0]['dataset_id'], new_id)
        with self.assertRaisesRegex(ValueError, '未结束的质量识别批次'):
            self.service.enqueue_propella_quality(
                self.user_id, group_id, [recognized_id], skip_recognized=True)
        self.service.terminate_quality(self.user_id)
        rerun = self.service.enqueue_propella_quality(
            self.user_id, group_id, [recognized_id], skip_recognized=False)
        self.assertEqual(rerun['queued'], 1)

    def test_start_button_reenables_after_concurrency_rejection(self):
        from nicegui import Client, ui
        from app.ui_quality_recognition import quality_recognition_page

        self._dataset(self.root / 'retry-leaf', 'retry-leaf', 2, None, 1, 1)
        self.service.save_endpoint_group(self.user_id, 'retry-group', 'quality-model', '',
                                         ['http://localhost:8000/v1/chat/completions'])
        buttons = {}
        number = ui.number
        button = ui.button
        inputs = {}

        def capture_button(text='', *, on_click=None, **kwargs):
            element = button(text, on_click=on_click, **kwargs)
            buttons[text] = (element, on_click)
            return element

        def capture_number(label, **kwargs):
            element = number(label, **kwargs)
            inputs[label] = element
            return element

        async def submit_twice():
            with (
                Client(ui.page('/test-quality-retry')) as client,
                patch('app.ui_quality_recognition.shell',
                      side_effect=lambda *_: ({'id': self.user_id}, ui.column())),
                patch('app.ui_quality_recognition.batch_progress_section'),
                patch('app.ui_quality_recognition.has_management_access', return_value=True),
                patch.object(ui, 'button', side_effect=capture_button),
                patch.object(ui, 'number', side_effect=capture_number),
                patch.object(ui, 'timer') as timer,
                patch.object(ui, 'notify') as notify,
            ):
                try:
                    quality_recognition_page(self.service)
                    await timer.call_args_list[0].args[1]()
                    start, submit = buttons['开始识别']
                    self.assertTrue(start.enabled)

                    concurrency = inputs['Endpoint 请求并发度']
                    concurrency.max = 2  # Simulate a page opened before the endpoint limit fell.
                    concurrency.value = 2
                    await submit()
                    self.assertIn('不能超过可用最大并发数', notify.call_args.args[0])
                    self.assertEqual(self.service.quality_progress(self.user_id)['pending'], 0)
                    self.assertTrue(start.enabled)

                    concurrency.value = 1
                    await submit()
                    self.assertEqual(self.service.quality_progress(self.user_id)['pending'], 1)
                    self.assertFalse(start.enabled)
                finally:
                    client.delete()

        asyncio.run(submit_twice())

    def test_quality_concurrency_is_validated_and_saved_per_job(self):
        leaf_id = self._dataset(self.root / 'parallel-leaf', 'parallel-leaf', 2, None, 1, 1)
        group_id = self.service.save_endpoint_group(
            self.user_id, 'parallel-propella', 'propella-1-4b', '', [
                'http://localhost:8000/v1/chat/completions',
                'http://localhost:8001/v1/chat/completions',
            ])
        with self.assertRaisesRegex(ValueError, '不能超过可用最大并发数'):
            self.service.enqueue_propella_quality(self.user_id, group_id, [leaf_id],
                                                  concurrency=3)
        with self.assertRaisesRegex(ValueError, '至少为 1'):
            self.service.enqueue_propella_quality(self.user_id, group_id, [leaf_id],
                                                  concurrency=0)
        report = self.service.enqueue_propella_quality(self.user_id, group_id, [leaf_id],
                                                       concurrency=2)
        job = self.service.db.one('SELECT llm_concurrency FROM quality_jobs WHERE batch_id=?',
                                  (report['batch_id'],))
        self.assertEqual(job['llm_concurrency'], 2)

    def test_one_click_group_prefers_propella_then_most_recent_quality_group(self):
        general_id = self.service.save_endpoint_group(
            self.user_id, 'general-llm', 'generic-model', '',
            ['http://localhost:8001/v1/chat/completions'])
        propella_id = self.service.save_endpoint_group(
            self.user_id, 'quality-propella', 'ellamind/propella-1-4b', '',
            ['http://localhost:8000/v1/chat/completions'])
        self.assertEqual(self.service.preferred_propella_group(self.user_id)['id'], propella_id)

        leaf_id = self._dataset(self.root / 'one-click-leaf', 'one-click-leaf', 2, None, 1, 1)
        self.service.enqueue_propella_quality(self.user_id, general_id, [leaf_id])
        self.assertEqual(self.service.preferred_propella_group(self.user_id)['id'], general_id)

    def test_quality_jobs_can_pause_resume_and_terminate(self):
        leaf_id = self._dataset(self.root / 'controlled-leaf', 'controlled-leaf', 2, None, 1, 1)
        group_id = self.service.save_endpoint_group(
            self.user_id, 'propella-control', 'ellamind/propella-1-4b', '',
            ['http://localhost:8000/v1/chat/completions'])
        self.service.enqueue_propella_quality(self.user_id, group_id, [leaf_id])

        paused = self.service.pause_quality(self.user_id)
        self.assertEqual(paused['queued_paused'], 1)
        self.assertEqual(self.service.quality_progress(self.user_id)['paused'], 1)
        self.assertEqual(self.service.resume_quality(self.user_id), 1)
        self.assertEqual(self.service.quality_progress(self.user_id)['pending'], 1)

        terminated = self.service.terminate_quality(self.user_id)
        self.assertEqual(terminated['queued_terminated'], 1)
        progress = self.service.quality_progress(self.user_id)
        self.assertEqual(progress['terminated'], 1)
        self.assertEqual(progress['remaining'], 0)

    def test_terminate_quality_clears_only_unowned_running_jobs(self):
        ids = [self._dataset(self.root / str(i), str(i), 2, None, 1, 1) for i in range(3)]
        group = self.service.save_endpoint_group(self.user_id, 'quality', 'model', '',
                                                 ['http://localhost:8000'])
        batch = self.service.enqueue_propella_quality(self.user_id, group, ids)['batch_id']
        with self.service.db.connect() as conn:
            conn.execute("UPDATE quality_jobs SET status='running' WHERE batch_id=?", (batch,))
            active = conn.execute('SELECT MIN(id) FROM quality_jobs WHERE batch_id=?', (batch,)).fetchone()[0]
        self.service._quality_active = Future()
        self.service._quality_job_id = active
        report = self.service.terminate_quality(self.user_id)
        self.assertEqual(report['orphaned_terminated'], 2)
        self.assertEqual(report['running_stop_requested'], 1)
        self.assertEqual(self.service.quality_progress(self.user_id)['remaining'], 1)
        self.assertEqual(self.service.db.one("SELECT id FROM quality_jobs WHERE status='running'")[0], active)
        self.service._quality_active.set_result(None)
        self.service.terminate_quality(self.user_id)
        self.assertEqual(self.service.quality_progress(self.user_id)['remaining'], 0)

    def test_restart_does_not_requeue_termination_requested_quality_job(self):
        dataset_ids = [
            self._dataset(self.root / f'restart-{index}', f'restart-{index}', 2, None, 1, 1)
            for index in range(3)
        ]
        group_id = self.service.save_endpoint_group(
            self.user_id, 'quality-restart', 'quality-model', '',
            ['http://localhost:8000/v1/chat/completions'])
        report = self.service.enqueue_propella_quality(self.user_id, group_id, dataset_ids)
        with self.service.db.connect() as conn:
            rows = list(conn.execute('SELECT id FROM quality_jobs WHERE batch_id=? ORDER BY id',
                                     (report['batch_id'],)))
            conn.execute("UPDATE quality_jobs SET status='running',stop_action='terminate',"
                         "cancel_requested=1 WHERE id=?", (rows[0]['id'],))
            conn.execute("UPDATE quality_jobs SET status='running',stop_action='pause',"
                         "cancel_requested=1,pause_group_id='pause-token' WHERE id=?",
                         (rows[1]['id'],))
            conn.execute("UPDATE quality_jobs SET status='running' WHERE id=?", (rows[2]['id'],))
        self.assertEqual(self.service.recover_interrupted_quality_jobs(), 1)
        jobs = list(self.service.db.all('SELECT status,stop_action,cancel_requested FROM quality_jobs '
                                        'WHERE batch_id=? ORDER BY id', (report['batch_id'],)))
        self.assertEqual([job['status'] for job in jobs], ['terminated', 'paused', 'pending'])
        self.assertEqual(jobs[0]['stop_action'], 'terminate')
        self.assertEqual(jobs[1]['stop_action'], 'pause')
        self.assertEqual(jobs[2]['cancel_requested'], 0)
        self.assertEqual(self.service.quality_progress(self.user_id)['remaining'], 2)
        self.assertEqual(self.service.recover_interrupted_quality_jobs(), 0)
        self.assertEqual(self.service.quality_progress(self.user_id)['remaining'], 2)

    def test_quality_progress_is_server_side_paginated(self):
        dataset_ids = [
            self._dataset(self.root / f'paged-{index:02d}', f'paged-{index:02d}', 2, None, 1, 1)
            for index in range(25)
        ]
        group_id = self.service.save_endpoint_group(
            self.user_id, 'propella-paged', 'ellamind/propella-1-4b', '',
            ['http://localhost:8000/v1/chat/completions'])
        self.service.enqueue_propella_quality(self.user_id, group_id, dataset_ids)

        first = self.service.quality_progress(self.user_id, page=1, page_size=10)
        last = self.service.quality_progress(self.user_id, page=3, page_size=10)
        overflow = self.service.quality_progress(self.user_id, page=99, page_size=10)
        summary_only = self.service.quality_progress(
            self.user_id, page=1, page_size=10, include_jobs=False)
        self.assertEqual((first['page'], first['page_count'], len(first['jobs'])), (1, 3, 10))
        self.assertEqual((last['page'], len(last['jobs'])), (3, 5))
        self.assertEqual((overflow['page'], len(overflow['jobs'])), (3, 5))
        self.assertEqual(first['jobs'][0]['dataset_id'], dataset_ids[0])
        self.assertEqual(last['jobs'][-1]['dataset_id'], dataset_ids[-1])
        self.assertEqual(summary_only['jobs'], [])
        self.assertEqual(summary_only['total'], 25)

        with self.service.db.connect() as conn:
            conn.execute("UPDATE quality_jobs SET status='running' WHERE dataset_id IN (?,?)",
                         (dataset_ids[2], dataset_ids[15]))
            conn.execute("UPDATE quality_jobs SET status='failed' WHERE dataset_id=?",
                         (dataset_ids[3],))
        running = self.service.quality_progress(
            self.user_id, page=1, page_size=1, statuses=['running'])
        self.assertEqual(running['total'], 25)
        self.assertEqual((running['filtered_total'], running['page_count']), (2, 2))
        self.assertEqual([job['dataset_id'] for job in running['jobs']], [dataset_ids[2]])
        running_second = self.service.quality_progress(
            self.user_id, page=2, page_size=1, statuses=['running'])
        self.assertEqual([job['dataset_id'] for job in running_second['jobs']], [dataset_ids[15]])
        combined = self.service.quality_progress(
            self.user_id, statuses=['running', 'failed'])
        self.assertEqual(combined['filtered_total'], 3)
        self.assertEqual({job['status'] for job in combined['jobs']}, {'running', 'failed'})
        empty = self.service.quality_progress(self.user_id, statuses=['done'])
        self.assertEqual((empty['filtered_total'], empty['jobs'], empty['page_count']), (0, [], 1))
        with self.assertRaisesRegex(ValueError, '状态筛选无效'):
            self.service.quality_progress(self.user_id, statuses=['unknown'])

    def test_quality_results_export_and_import_include_annotation_asset(self):
        leaf_id = self._dataset(self.root / 'portable-leaf', 'portable-leaf', 2, None, 1, 1)
        group_id = self.service.save_endpoint_group(
            self.user_id, 'propella-portable', 'ellamind/propella-1-4b', '',
            ['http://localhost:8000/v1/chat/completions'])
        asset = Path(self.temp.name) / 'portable.jsonl.zst'
        asset.write_bytes(b'compressed annotations')
        self.service._save_propella_result({
            'user_id': self.user_id, 'dataset_id': leaf_id, 'endpoint_group_id': group_id,
        }, {
            'model_name': 'propella-portable', 'sample_size': 3, 'source_records': 9,
            'valid_annotations': 3, 'failed_annotations': 0,
            'stats': {'counts': {'content_quality': {'good': 3}}},
            'asset_path': str(asset),
        })
        exported = self.service.export_quality_results(self.user_id)
        self.assertTrue(exported.startswith(b'PK'))
        with self.service.db.connect() as conn:
            conn.execute('DELETE FROM catalog_quality_results WHERE user_id=?', (self.user_id,))
        report = self.service.import_quality_results(self.user_id, exported)
        self.assertEqual(report, {'imported': 1, 'skipped': []})
        restored = self.service.propella_quality_result(self.user_id, leaf_id)
        self.assertEqual(restored['stats']['counts']['content_quality'], {'good': 3})
        self.assertEqual(Path(restored['asset_path']).read_bytes(), b'compressed annotations')

    def test_bottom_k_is_deterministic_and_returns_requested_sample(self):
        source = self.root / 'records.jsonl'
        source.write_text('\n'.join(json.dumps({'text': f'row {index}'})
                                    for index in range(30)), encoding='utf-8')
        first, scanned = bottom_k_references([source], 7, 'fixed-seed')
        second, _ = bottom_k_references([source], 7, 'fixed-seed')
        self.assertEqual(scanned, 30)
        self.assertEqual(first, second)
        documents = list(selected_documents(first))
        self.assertEqual(len(documents), 7)
        self.assertTrue(all('row ' in document for _, _, document in documents))

    def test_annotation_can_use_bottom_k_sampling(self):
        path = self.root / 'bottom-k-leaf'
        dataset_id = self._dataset(path, 'bottom-k-leaf', 2, None, 1, 1)
        source = path / 'data.jsonl'
        source.write_text('\n'.join(json.dumps({'text': f'row {index}'})
                                    for index in range(30)), encoding='utf-8')
        annotation = self._valid_annotation()
        with patch('app.propella_quality.group_parallelism', return_value=1), \
                patch('app.propella_quality.group_completion',
                      return_value=(json.dumps(annotation), 'propella-test')):
            result = annotate_dataset(
                self.service.db, self.config, self.user_id,
                self.service.dataset(self.user_id, dataset_id), 1,
                sample_limit=7, sampling_method='bottom_k')
        self.assertEqual(result['source_records'], 30)
        self.assertEqual(result['sample_size'], 7)
        self.assertEqual(result['valid_annotations'], 7)
        with zstd.open(result['asset_path'], 'rt', encoding='utf-8') as stream:
            saved_indexes = {json.loads(line)['row_index'] for line in stream}
        self.assertEqual(len(saved_indexes), 7)
        self.assertTrue(all(0 <= index < 30 for index in saved_indexes))

    def test_file_prefix_plan_limits_each_selected_file_to_ten_percent(self):
        files = []
        for index in range(5):
            path = self.root / f'shard-{index}.jsonl'
            path.write_text('\n'.join(json.dumps({'text': f'{index}-{row}'})
                                      for row in range(100)), encoding='utf-8')
            files.append(path)
        first, estimated = file_prefix_plan(files, 20, 'fixed-seed')
        second, _ = file_prefix_plan(files, 20, 'fixed-seed')
        self.assertEqual(first, second)
        self.assertEqual(sum(first.values()), 20)
        self.assertEqual(len(first), 2)
        self.assertTrue(all(quota <= 10 for quota in first.values()))
        self.assertEqual(estimated, 500)
        self.assertTrue(all(row_index < 10 for _, row_index, _ in prefix_documents(first)))

    def test_file_prefix_plan_relaxes_limit_after_all_files_selected(self):
        files = []
        for index in range(2):
            path = self.root / f'small-{index}.jsonl'
            path.write_text('\n'.join(json.dumps({'text': f'{index}-{row}'})
                                      for row in range(20)), encoding='utf-8')
            files.append(path)
        quotas, estimated = file_prefix_plan(files, 15, 'fixed-seed')
        self.assertEqual(sum(quotas.values()), 15)
        self.assertEqual(len(quotas), 2)
        self.assertEqual(estimated, 40)
        self.assertEqual(len(list(prefix_documents(quotas))), 15)

    def test_file_prefix_plan_handles_compressed_jsonl(self):
        path = self.root / 'compressed.jsonl.zst'
        rows = '\n'.join(json.dumps({'text': f'row {index}'}) for index in range(20))
        path.write_bytes(zstd.ZstdCompressor().compress(rows.encode('utf-8')))
        quotas, estimated = file_prefix_plan([path], 5, 'fixed-seed')
        self.assertEqual(quotas, {str(path): 5})
        self.assertEqual(estimated, 20)
        self.assertEqual(len(list(prefix_documents(quotas))), 5)

    def test_annotation_writes_compressed_asset_and_statistics(self):
        path = self.root / 'quality-leaf'
        dataset_id = self._dataset(path, 'quality-leaf', 2, None, 1, 1)
        (path / 'data.jsonl').write_text(
            '\n'.join(json.dumps({'text': f'document {index}'}) for index in range(4)),
            encoding='utf-8')
        dataset = self.service.dataset(self.user_id, dataset_id)
        annotation = {
            'content_integrity': 'complete', 'content_ratio': 'complete_content',
            'content_length': 'brief', 'one_sentence_description': 'A compact test document.',
            'content_type': ['reference'], 'business_sector': ['general_interest'],
            'technical_content': ['non_technical'], 'information_density': 'dense',
            'content_quality': 'good', 'audience_level': 'general',
            'commercial_bias': 'none', 'time_sensitivity': 'evergreen',
            'content_safety': 'safe', 'educational_value': 'basic',
            'reasoning_indicators': 'minimal', 'pii_presence': 'no_pii',
            'regional_relevance': ['culturally_neutral'], 'country_relevance': ['none'],
        }
        with patch('app.propella_quality.group_parallelism', return_value=2) as parallelism, \
                patch('app.propella_quality.group_completion',
                      return_value=(json.dumps(annotation), 'propella-test')) as completion:
            result = annotate_dataset(self.service.db, self.config, self.user_id, dataset, 1,
                                      sample_limit=3, concurrency=2)
        self.assertEqual(parallelism.call_args.args[-1], 2)
        self.assertEqual(completion.call_count, 3)
        for call in completion.call_args_list:
            self.assertEqual(call.args[4][0]['content'], PROPELLA_SYSTEM_PROMPT)
            self.assertIn('<start_of_document>', call.args[4][1]['content'])
            self.assertNotIn('response_format', call.kwargs)
            self.assertEqual(call.kwargs['max_tokens'], 1200)
        self.assertEqual(result['sample_size'], 3)
        self.assertEqual(result['valid_annotations'], 3)
        self.assertEqual(result['stats']['counts']['content_quality'], {'good': 3})
        with zstd.open(result['asset_path'], 'rt', encoding='utf-8') as stream:
            saved = [json.loads(line) for line in stream]
        self.assertEqual(len(saved), 3)
        self.assertTrue(all(item['annotation']['content_quality'] == 'good' for item in saved))

    def test_context_overflow_retries_with_shorter_document(self):
        path = self.root / 'long-document-leaf'
        dataset_id = self._dataset(path, 'long-document-leaf', 2, None, 1, 1)
        (path / 'data.jsonl').write_text(json.dumps({'text': '长句。' * 20_000}),
                                         encoding='utf-8')
        annotation = self._valid_annotation()
        with patch('app.propella_quality.group_parallelism', return_value=1), \
                patch('app.propella_quality.group_completion', side_effect=[
                    RuntimeError("组内所有 Endpoint 请求失败：Endpoint HTTP 400: "
                                 "This model's maximum context length is 16384 tokens. "
                                 "However, your request has 45239 input tokens."),
                    (json.dumps(annotation), 'quality-model'),
                ]) as completion:
            result = annotate_dataset(self.service.db, self.config, self.user_id,
                                      self.service.dataset(self.user_id, dataset_id), 1,
                                      sample_limit=1)
        first = completion.call_args_list[0].args[4][1]['content']
        second = completion.call_args_list[1].args[4][1]['content']
        self.assertLess(len(second.encode('utf-8')), len(first.encode('utf-8')))
        self.assertEqual(result['valid_annotations'], 1)

    def test_schema_error_is_corrected_once_with_higher_temperature(self):
        path = self.root / 'retry-schema-leaf'
        dataset_id = self._dataset(path, 'retry-schema-leaf', 2, None, 1, 1)
        (path / 'data.jsonl').write_text(json.dumps({'text': 'sample'}), encoding='utf-8')
        valid = self._valid_annotation()
        invalid = dict(valid, regional_relevance=['european', 'north_american',
                                                   'east_asian', 'south_asian'])
        calls = []
        messages = []

        def completion(*_args, **kwargs):
            calls.append(kwargs)
            messages.append(_args[4])
            return json.dumps(invalid if len(calls) == 1 else valid), 'propella-test'

        events = []
        with patch('app.propella_quality.group_parallelism', return_value=1), \
                patch('app.propella_quality.group_completion', side_effect=completion):
            result = annotate_dataset(self.service.db, self.config, self.user_id,
                                      self.service.dataset(self.user_id, dataset_id), 1,
                                      sample_limit=1,
                                      trace=lambda event, details: events.append((event, details)))
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]['temperature'], 0)
        self.assertEqual(calls[1]['temperature'], 0.2)
        self.assertEqual(calls[1]['max_tokens'], 1200)
        self.assertIn('regional_relevance', messages[1][-1]['content'])
        self.assertIn('最多只能有 3 项', messages[1][-1]['content'])
        self.assertEqual(result['valid_annotations'], 1)
        self.assertEqual(result['failed_annotations'], 0)
        self.assertEqual(result['retry_attempted'], 1)
        self.assertEqual(result['retry_recovered'], 1)
        self.assertEqual(result['stats']['retry']['recovered'], 1)
        self.assertTrue(any(event == 'retry_recovered' for event, _ in events))

    def test_truncated_json_retry_raises_output_limit(self):
        path = self.root / 'retry-length-leaf'
        dataset_id = self._dataset(path, 'retry-length-leaf', 2, None, 1, 1)
        (path / 'data.jsonl').write_text(json.dumps({'text': 'sample'}), encoding='utf-8')
        valid = self._valid_annotation()
        calls = []

        def completion(*_args, **kwargs):
            calls.append(kwargs)
            kwargs['response_info']({'finish_reason': 'length' if len(calls) == 1 else 'stop'})
            return ('{"content_integrity":', 'propella-test') if len(calls) == 1 else (
                json.dumps(valid), 'propella-test')

        with patch('app.propella_quality.group_parallelism', return_value=1), \
                patch('app.propella_quality.group_completion', side_effect=completion):
            result = annotate_dataset(self.service.db, self.config, self.user_id,
                                      self.service.dataset(self.user_id, dataset_id), 1,
                                      sample_limit=1)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1]['max_tokens'], 2400)
        self.assertEqual(calls[1]['temperature'], 0.2)
        self.assertEqual(result['retry_recovered'], 1)

    def test_transient_endpoint_failure_retries_once(self):
        path = self.root / 'retry-endpoint-leaf'
        dataset_id = self._dataset(path, 'retry-endpoint-leaf', 2, None, 1, 1)
        (path / 'data.jsonl').write_text(json.dumps({'text': 'sample'}), encoding='utf-8')
        valid = self._valid_annotation()
        calls = []

        def completion(*_args, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise RuntimeError('组内所有 Endpoint 请求失败：Endpoint HTTP 503')
            return json.dumps(valid), 'propella-test'

        with patch('app.propella_quality.group_parallelism', return_value=1), \
                patch('app.propella_quality.group_completion', side_effect=completion):
            result = annotate_dataset(self.service.db, self.config, self.user_id,
                                      self.service.dataset(self.user_id, dataset_id), 1,
                                      sample_limit=1)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1]['temperature'], 0.2)
        self.assertEqual(result['retry_recovered'], 1)

    def test_persistent_schema_error_counts_one_failed_record(self):
        path = self.root / 'retry-exhausted-leaf'
        dataset_id = self._dataset(path, 'retry-exhausted-leaf', 2, None, 1, 1)
        (path / 'data.jsonl').write_text('\n'.join(json.dumps({'text': str(index)})
                                                   for index in range(2)), encoding='utf-8')
        valid = self._valid_annotation()
        invalid = dict(valid, regional_relevance=['european', 'north_american',
                                                   'east_asian', 'south_asian'])
        calls = []

        def completion(*_args, **kwargs):
            calls.append(kwargs)
            return json.dumps(valid if len(calls) == 1 else invalid), 'propella-test'

        with patch('app.propella_quality.group_parallelism', return_value=1), \
                patch('app.propella_quality.group_completion', side_effect=completion):
            result = annotate_dataset(self.service.db, self.config, self.user_id,
                                      self.service.dataset(self.user_id, dataset_id), 1,
                                      sample_limit=2)
        self.assertEqual(len(calls), 3)
        self.assertEqual(result['valid_annotations'], 1)
        self.assertEqual(result['failed_annotations'], 1)
        self.assertEqual(result['retry_attempted'], 1)
        self.assertEqual(result['retry_recovered'], 0)
        self.assertEqual(result['retry_failed'], 1)

    def test_annotation_failure_trace_is_bounded_and_excludes_document(self):
        path = self.root / 'bad-quality-leaf'
        dataset_id = self._dataset(path, 'bad-quality-leaf', 2, None, 1, 1)
        (path / 'data.jsonl').write_text(
            json.dumps({'text': 'private-document-sentinel'}), encoding='utf-8')
        events = []

        def bad_completion(*_args, **kwargs):
            kwargs['response_info']({'endpoint': 'http://localhost:8000',
                                     'finish_reason': 'length', 'content_chars': 0})
            return '', 'propella-test'

        with patch('app.propella_quality.group_parallelism', return_value=1), \
                patch('app.propella_quality.group_completion', side_effect=bad_completion) as completion:
            with self.assertRaisesRegex(RuntimeError, '未产生有效标注'):
                annotate_dataset(self.service.db, self.config, self.user_id,
                                 self.service.dataset(self.user_id, dataset_id), 1,
                                 sample_limit=1, trace=lambda event, details: events.append((event, details)))
        self.assertEqual(completion.call_count, 2)
        failure = next(details for event, details in events if event == 'failure')
        self.assertEqual(failure['response']['finish_reason'], 'length')
        self.assertEqual(failure['response']['failure_stage'], 'json_parse')
        self.assertEqual(failure['response']['content_kind'], 'empty')
        self.assertEqual(failure['response']['json_error_position'], 0)
        self.assertNotIn('content_preview', failure['response'])
        self.assertTrue(any(event == 'diagnostic_config' for event, _ in events))
        self.assertNotIn('private-document-sentinel', str(events))

    def test_annotation_schema_failure_logs_field_and_invalid_enum(self):
        path = self.root / 'bad-schema-leaf'
        dataset_id = self._dataset(path, 'bad-schema-leaf', 2, None, 1, 1)
        (path / 'data.jsonl').write_text(json.dumps({'text': 'private-document-sentinel'}),
                                         encoding='utf-8')
        annotation = {
            name: ('test document' if name == 'one_sentence_description' else
                   ['none'] if name == 'country_relevance' else
                   [values[0]] if name in MULTI_PROPERTIES else values[0])
            for name, values in PROPERTIES.items()
        }
        annotation['content_length'] = 'moderate 500-2k'
        events = []
        with patch('app.propella_quality.group_parallelism', return_value=1), \
                patch('app.propella_quality.group_completion',
                      return_value=(json.dumps(annotation), 'propella-test')):
            with self.assertRaisesRegex(RuntimeError, '未产生有效标注'):
                annotate_dataset(self.service.db, self.config, self.user_id,
                                 self.service.dataset(self.user_id, dataset_id), 1,
                                 sample_limit=1, trace=lambda event, details: events.append((event, details)))
        failure = next(details for event, details in events if event == 'failure')
        self.assertEqual(failure['response']['failure_stage'], 'schema_validation')
        self.assertEqual(failure['response']['schema_field'], 'content_length')
        self.assertEqual(failure['response']['schema_rule'], 'enum')
        self.assertEqual(failure['response']['invalid_value'], "'moderate 500-2k'")
        self.assertNotIn('private-document-sentinel', str(events))

    def test_failed_response_preview_requires_explicit_opt_in(self):
        path = self.root / 'preview-leaf'
        dataset_id = self._dataset(path, 'preview-leaf', 2, None, 1, 1)
        (path / 'data.jsonl').write_text(json.dumps({'text': 'sample'}), encoding='utf-8')
        events = []
        with patch.dict(os.environ, {'PROPELLA_DEBUG_RESPONSE_PREVIEW': '1'}), \
                patch('app.propella_quality.group_parallelism', return_value=1), \
                patch('app.propella_quality.group_completion',
                      return_value=('not json', 'propella-test')):
            with self.assertRaisesRegex(RuntimeError, '未产生有效标注'):
                annotate_dataset(self.service.db, self.config, self.user_id,
                                 self.service.dataset(self.user_id, dataset_id), 1,
                                 sample_limit=1, trace=lambda event, details: events.append((event, details)))
        failure = next(details for event, details in events if event == 'failure')
        self.assertEqual(failure['response']['content_preview'], 'not json')


if __name__ == '__main__':
    unittest.main()
