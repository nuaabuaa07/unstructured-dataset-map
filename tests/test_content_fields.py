from __future__ import annotations

import json
import gzip
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import duckdb

from app.config import Config
from app.content_fields import _duckdb_field_stats, _apply_model_roles, default_sql, profile_fields, validate_sql
from app.database import Database
from app.propella_quality import iter_file_records
from app.scanner import format_of, is_data_file
from app.services import PlatformService


class ContentFieldTests(unittest.TestCase):
    def test_field_profile_classifies_date_url_array_and_excludes_identifiers(self):
        records = [
            {'id': f'id-{i}', 'language': 'zh' if i % 2 else 'en',
             'published_at': f'2026-11-{i + 1:02d}T12:00:00Z',
             'source_url': f'https://example.com/{i}', 'tags': ['news', 'ai']}
            for i in range(10)
        ]
        fields = {item['field_path']: item for item in profile_fields(records)}
        self.assertFalse(fields['id']['candidate'])
        self.assertEqual(fields['published_at']['hint'], 'date_month')
        self.assertEqual(fields['source_url']['hint'], 'url_domain')
        self.assertEqual(fields['tags']['hint'], 'array_elements')
        self.assertTrue(fields['language']['candidate'])

    def test_sql_guard_accepts_cte_and_rejects_external_or_unrelated_queries(self):
        field = {'json_pointer': '/language'}
        self.assertIn('GROUP BY', validate_sql(default_sql(field, 'identity'), '/language'))
        with self.assertRaises(ValueError):
            validate_sql("SELECT * FROM read_parquet('/etc/passwd')")
        with self.assertRaises(ValueError):
            validate_sql("SELECT 1; SELECT 2")
        with self.assertRaises(ValueError):
            validate_sql(default_sql(field, 'identity'), '/source_url')
        with self.assertRaises(ValueError):
            validate_sql("SELECT ' /language' AS dimension_value, COUNT(*) AS count "
                         "FROM records GROUP BY 1", '/language')
        with self.assertRaises(ValueError):
            validate_sql("SELECT a.dimension_value, COUNT(*) AS count FROM records a "
                         "JOIN records b ON a.row_id=b.row_id GROUP BY a.dimension_value")

    def test_gzip_jsonl_is_detected_and_streamed(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'part.jsonl.gz'
            with gzip.open(path, 'wt', encoding='utf-8') as output:
                output.write('{"language":"zh"}\n{"language":"en"}\n')
            self.assertTrue(is_data_file(path.name))
            self.assertEqual(format_of(path.name), 'jsonl.gz')
            self.assertEqual([row['language'] for row in iter_file_records(path)], ['zh', 'en'])

    def test_numeric_bins_follow_profile_range(self):
        records = [{'score': i / 100} for i in range(101)]
        field = profile_fields(records)[0]
        self.assertEqual(field['hint'], 'numeric_bins')
        sql = validate_sql(default_sql(field, field['hint']), '/score')
        con = duckdb.connect()
        try:
            con.execute('CREATE TABLE records (payload VARCHAR)')
            con.executemany('INSERT INTO records VALUES (?)',
                            [(json.dumps(record),) for record in records])
            distribution = con.execute(sql).fetchall()
        finally:
            con.close()
        self.assertGreater(len(distribution), 1)
        self.assertEqual(sum(count for _, count in distribution), len(records))

    def test_question_answer_roles_and_blank_values(self):
        records = [
            {'problem': f'Problem {i}', 'solution': f'Solution {i}',
             'answer': f'Answer {i}', 'source': '  ' if i == 0 else None if i == 1 else 'web'}
            for i in range(4)
        ]
        records.append({'problem': 'Problem 4', 'solution': 'Solution 4', 'answer': 'Answer 4'})
        fields = profile_fields(records)
        con = duckdb.connect()
        try:
            con.execute('CREATE TABLE records (payload VARCHAR)')
            con.executemany('INSERT INTO records VALUES (?)',
                            [(json.dumps(record),) for record in records])
            _duckdb_field_stats(con, fields, len(records))
        finally:
            con.close()
        _apply_model_roles(fields, [
            {'field_path': name, 'semantic_type': 'dimension', 'reason': '模型误判'}
            for name in ('problem', 'solution', 'answer')])
        by_name = {field['field_path']: field for field in fields}
        for name in ('problem', 'solution', 'answer'):
            self.assertEqual(by_name[name]['semantic_type'], 'content')
            self.assertFalse(by_name[name]['candidate'])
        self.assertEqual(by_name['source']['null_count'], 3)
        self.assertEqual(by_name['source']['null_rate'], 0.6)
        self.assertEqual(by_name['source']['distinct_count'], 1)

    def test_end_to_end_job_saves_llm_sql_and_scoped_paged_result(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            root = base / 'datasets'
            leaf = root / 'corpus'
            leaf.mkdir(parents=True)
            (leaf / 'part.jsonl').write_text('\n'.join(json.dumps({
                'language': 'zh' if i % 2 else 'en',
                'source_url': f'https://example.com/{i}',
                'text': f'document {i}',
            }) for i in range(100)) + '\n', encoding='utf-8')
            config = Config(base, base / 'db.sqlite3', base / 'users', '127.0.0.1',
                            8790, 300, 60, 65536, 65536, (str(root),), '', '', 30)
            service = PlatformService(Database(config.database), config)
            uid = service.register('content_user', 'strong-password')
            other = service.register('other_user', 'strong-password')
            root_id = service.roots(uid)[0]['id']
            with service.db.connect() as conn:
                dataset_id = conn.execute('''INSERT INTO catalog_datasets(user_id,root_id,path,name,
                    direct_files,direct_data_files,file_count,data_file_count)
                    VALUES(?,?,?,?,1,1,1,1)''',
                    (uid, root_id, str(leaf.resolve()), 'corpus')).lastrowid
            group = service.save_endpoint_group(uid, 'content', 'test-model', '',
                ['http://localhost:8000/v1/chat/completions'])
            sql = ("WITH v AS (SELECT UPPER(json_extract_string(payload, '/language')) "
                   "AS dimension_value FROM records) SELECT dimension_value, "
                   "COUNT(*) AS count FROM v GROUP BY dimension_value ORDER BY count DESC LIMIT 20")
            plan = {'fields': [
                {'field_path': 'language', 'semantic_type': 'dimension', 'reason': '语言类别'},
                {'field_path': 'source_url', 'semantic_type': 'dimension', 'reason': '可按域名归并'},
                {'field_path': 'text', 'semantic_type': 'content', 'reason': '文档正文'},
            ], 'dimensions': [{'field_path': 'language', 'display_name': '语言',
                    'role': 'dimension', 'transform': 'identity', 'sql': sql,
                    'explanation': '语言枚举'}]}
            with patch('app.content_fields.group_completion', return_value=(json.dumps(plan), 'test-model')):
                report = service.enqueue_content_recognition(
                    uid, group, [dataset_id], sample_limit=20, sampling_method='bottom_k')
                self.assertEqual(report['queued'], 1)
                with patch('app.services.diagnostic_logger.info') as log_info:
                    self.assertEqual(service.dispatch_content_jobs(), 1)
                    next(iter(service._content_active)).result(timeout=10)
                messages = [call.args[0] for call in log_info.call_args_list]
                self.assertTrue(any('任务开始' in message for message in messages))
                self.assertTrue(any('任务进度' in message for message in messages))
                self.assertTrue(any('任务结束' in message for message in messages))
            summary = service.content_job_progress(uid, include_jobs=False)
            self.assertEqual(summary['total'], 1)
            self.assertEqual(summary['counts']['done'], 1)
            self.assertEqual(summary['jobs'], [])
            self.assertEqual(len(service.content_job_progress(uid)['jobs']), 1)
            result = service.content_result_overview(uid, dataset_id)
            self.assertIsNotNone(result)
            self.assertEqual(result['profile_version'], 2)
            self.assertEqual(result['sample_size'], 20)
            self.assertEqual(result['scanned_records'], 100)
            dimensions = service.content_dimensions_page(uid, result['id'], limit=1)
            self.assertEqual(dimensions[0]['display_name'], '语言')
            self.assertEqual(dimensions[0]['stats']['sql_source'], 'model')
            self.assertEqual(sum(item['count'] for item in dimensions[0]['stats']['values']), 20)
            self.assertEqual(len(service.content_dimensions_page(other, result['id'])), 2)
            self.assertIsNotNone(service.content_result_overview(other, dataset_id))
            self.assertEqual(service.enqueue_content_recognition(uid, group, [dataset_id])['skipped_recognized'], 1)


if __name__ == '__main__':
    unittest.main()
