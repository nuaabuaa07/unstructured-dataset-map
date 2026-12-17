from __future__ import annotations

import json
import re
import threading
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import duckdb

from app.database import Database
from app.scanner import is_under
from app.sql_exploration import (_generation_error_code, clear_history, generate_sql,
                                 history, preview_target, run_query, validate_sql)


class _Service:
    def __init__(self, db, root):
        self.db = db
        self.root = root
        self.blocked = root / 'blocked'

    def resolve_user_path(self, user_id, target):
        path = Path(target).resolve()
        if user_id != 1 or not is_under(path, self.root):
            raise PermissionError('路径不在当前账号的根目录内')
        if is_under(path, self.blocked):
            raise PermissionError('路径被黑名单排除')
        return path

    def rules(self, user_id):
        return [{'path': str(self.blocked), 'kind': 'deny'}]


class SqlExplorationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = (Path(self.temp.name) / 'datasets').resolve()
        self.root.mkdir()
        self.service = _Service(Database(Path(self.temp.name) / 'test.sqlite3'), self.root)
        self.service.config = object()
        with self.service.db.connect() as conn:
            conn.execute("INSERT INTO users(id,username,password_hash) VALUES(1,'alice','x')")
            conn.execute("INSERT INTO users(id,username,password_hash) VALUES(2,'bob','x')")
        for index, label in enumerate(('a', 'b', 'a'), 1):
            (self.root / f'part-{index}.jsonl').write_text(
                json.dumps({'category': label, 'value': index}) + '\n', encoding='utf-8')

    def test_unregistered_directory_query_and_history(self):
        result = run_query(self.service, 1, str(self.root),
                           'SELECT category, count(*) AS total FROM records GROUP BY category ORDER BY category')
        self.assertEqual(result['rows'], [{'category': 'a', 'total': 2},
                                          {'category': 'b', 'total': 1}])
        self.assertEqual(result['file_count'], 3)
        self.assertEqual(len(history(self.service, 1)), 1)
        self.assertEqual(history(self.service, 2), [])
        clear_history(self.service, 1)
        self.assertEqual(history(self.service, 1), [])

    def test_sql_cannot_read_another_file_or_write(self):
        for query in ("SELECT * FROM read_text('/etc/passwd')",
                      "SELECT * FROM read_parquet('/etc/passwd')",
                      "SELECT read_text('/etc/passwd') FROM records",
                      "SELECT sqlite_scan('/tmp/other.db', 'users') FROM records",
                      "SELECT unnest(tags) FROM records",
                      "COPY (SELECT * FROM records) TO '/tmp/out.csv'",
                      "ATTACH '/tmp/other.db' AS external",
                      'SELECT * FROM records; DELETE FROM records',
                      'SELECT * FROM secrets'):
            with self.subTest(query=query), self.assertRaises(ValueError):
                validate_sql(query)

    def test_blocked_path_and_symlink_are_not_read(self):
        blocked = self.root / 'blocked'
        blocked.mkdir()
        (blocked / 'secret.jsonl').write_text('{"secret":true}\n', encoding='utf-8')
        (self.root / 'external.jsonl').symlink_to(blocked / 'secret.jsonl')
        result = run_query(self.service, 1, str(self.root), 'SELECT count(*) AS total FROM records')
        self.assertEqual(result['rows'][0]['total'], 3)
        with self.assertRaises(PermissionError):
            run_query(self.service, 1, str(blocked), 'SELECT * FROM records')

    def test_glob_and_nested_json_filter_from_example(self):
        example = self.root / 'sample.json'
        example.write_text(json.dumps({'__dj__stats__': {'has_inconsistency': False},
                                       'inconsistency_details': '{"inconsistency_type":"none"}'}),
                           encoding='utf-8')
        result = run_query(self.service, 1, str(self.root / '*.json'),
                           'SELECT * FROM records WHERE __dj__stats__.has_inconsistency = false LIMIT 5')
        self.assertEqual(len(result['rows']), 1)
        self.assertEqual(result['target_path'], str(self.root / '*.json'))
        grouped = run_query(self.service, 1, str(self.root / '*.json'),
                            "SELECT json_extract_string(inconsistency_details, '$.inconsistency_type') "
                            'AS type, count(*) AS total FROM records GROUP BY 1')
        self.assertEqual(grouped['rows'], [{'type': 'none', 'total': 1}])

    def test_history_expires_after_seven_days(self):
        run_query(self.service, 1, str(self.root), 'SELECT count(*) AS total FROM records')
        with self.service.db.connect() as conn:
            conn.execute("UPDATE sql_exploration_history SET created_at=datetime('now','-8 days')")
        self.assertEqual(history(self.service, 1), [])

    def test_parquet_file_target(self):
        path = self.root / 'one.parquet'
        duckdb.sql("SELECT 7 AS score, 'ok' AS label").write_parquet(str(path))
        result = run_query(self.service, 1, str(path), 'SELECT * FROM records LIMIT 1')
        self.assertEqual(result['rows'], [{'score': 7, 'label': 'ok'}])

    def test_nested_sample_and_json_result_keep_structure(self):
        path = self.root / 'nested.jsonl'
        path.write_text(json.dumps({
            'stats': {'quality': {'score': 0.9}, 'tags': ['good', 'zh'],
                      'long_text': 'x' * 3000},
            'encoded_json': '{"source":"web"}',
        }) + '\n', encoding='utf-8')
        sample = preview_target(self.service, 1, str(path))['rows'][0]
        self.assertEqual(sample['stats']['quality'], {'score': 0.9})
        self.assertEqual(sample['stats']['tags'], ['good', 'zh'])
        self.assertLessEqual(len(sample['stats']['long_text']), 2000)
        self.assertEqual(sample['encoded_json'], '{"source":"web"}')
        result = run_query(self.service, 1, str(path),
                           'SELECT CAST(encoded_json AS JSON) AS parsed FROM records')
        self.assertEqual(result['rows'][0]['parsed'], {'source': 'web'})

    def test_ai_sql_is_validated_before_display(self):
        with patch('app.sql_exploration.group_completion', return_value=(
                'SELECT category, count(*) AS total FROM records GROUP BY category', 'model')) as completion:
            sql = generate_sql(self.service, 1, str(self.root), '按类别统计', 5,
                               trace_id='test-no-history')
        self.assertIn('COUNT(*)', sql)
        self.assertNotIn('previous_turns', completion.call_args.args[4][1]['content'])
        with patch('app.sql_exploration.group_completion', return_value=(
                "COPY (SELECT * FROM records) TO '/tmp/out.json'", 'model')):
            with self.assertRaises(ValueError):
                generate_sql(self.service, 1, str(self.root), '导出数据', 5)

    def test_generation_prompt_matches_allowed_query_examples(self):
        with patch('app.sql_exploration.group_completion', return_value=(
                'SELECT COUNT(*) AS total FROM records', 'model')) as completion:
            generate_sql(self.service, 1, str(self.root), '统计总数', 5)
        system = completion.call_args.args[4][0]['content']
        self.assertIn('COUNT_IF', system)
        self.assertIn('json_extract_string', system)
        self.assertIn('scores.semantic_completeness', system)
        self.assertIn('TRY_CAST', system)
        self.assertIn('FLOOR(score / 20) * 20', system)
        self.assertIn('__dj__stats__.llm_perplexity', system)
        self.assertIn('FROM records', system)
        self.assertIn('禁止文件路径、read_*、COPY', system)
        self.assertIn('COUNT_IF', validate_sql(
            'SELECT COUNT_IF(category = \'a\') AS matched FROM records'))

    def test_interval_request_retries_decile_sql(self):
        decile = ('WITH ranked AS (SELECT value, NTILE(10) OVER (ORDER BY value) AS decile '
                  'FROM records) SELECT decile, COUNT(*) AS cnt FROM ranked '
                  'GROUP BY decile ORDER BY decile')
        intervals = ('WITH buckets AS (SELECT FLOOR(value / 20) * 20 AS range_start '
                     'FROM records) SELECT range_start, COUNT(*) AS cnt FROM buckets '
                     'GROUP BY range_start ORDER BY range_start')
        with patch('app.sql_exploration.group_completion', side_effect=[
                (decile, 'model'), (intervals, 'model')]) as completion:
            sql = generate_sql(self.service, 1, str(self.root),
                               '查询 value 在不同区间桶的分布情况', 5)
        self.assertEqual(sql, intervals)
        self.assertEqual(completion.call_count, 2)
        self.assertIn('fixed_width_buckets', completion.call_args_list[0].args[4][1]['content'])

    def test_explicit_decile_request_keeps_ntile(self):
        decile = ('WITH ranked AS (SELECT value, NTILE(10) OVER (ORDER BY value) AS decile '
                  'FROM records) SELECT decile, COUNT(*) AS cnt FROM ranked '
                  'GROUP BY decile ORDER BY decile')
        with patch('app.sql_exploration.group_completion', return_value=(decile, 'model')) as completion:
            self.assertEqual(generate_sql(self.service, 1, str(self.root),
                                          '查询 value 的十分位分桶', 5), decile)
        self.assertEqual(completion.call_count, 1)

    def test_terminated_operation_does_not_publish_result(self):
        cancelled = threading.Event()
        cancelled.set()
        with self.assertRaises(InterruptedError):
            generate_sql(self.service, 1, str(self.root), '统计数量', 5,
                         cancelled=cancelled)
        with self.assertRaises(InterruptedError):
            run_query(self.service, 1, str(self.root),
                      'SELECT COUNT(*) AS total FROM records', cancelled=cancelled)
        self.assertEqual(history(self.service, 1), [])

        cancelled.clear()
        def cancel_before_chart(*_args, **_kwargs):
            cancelled.set()
            return 'bar'
        with patch('app.sql_exploration._choose_chart', side_effect=cancel_before_chart):
            with self.assertRaises(InterruptedError):
                run_query(self.service, 1, str(self.root),
                          'SELECT category, COUNT(*) AS total FROM records GROUP BY category',
                          cancelled=cancelled)
        self.assertEqual(history(self.service, 1), [])

    def test_deciles_and_monthly_aggregation(self):
        path = self.root / 'metrics.jsonl'
        path.write_text(''.join(json.dumps({
            'score': index,
            'event_time': f'2026-{1 if index <= 10 else 2:02d}-{(index - 1) % 10 + 1:02d}',
            'custom_time': f'2026/{1 if index <= 10 else 2:02d}/{(index - 1) % 10 + 1:02d}',
        }) + '\n' for index in range(1, 21)), encoding='utf-8')
        deciles = run_query(self.service, 1, str(path), '''
            WITH ranked AS (
                SELECT score, NTILE(10) OVER (ORDER BY score) AS decile FROM records
            )
            SELECT decile, COUNT(*) AS n, MIN(score) AS low, MAX(score) AS high
            FROM ranked GROUP BY decile ORDER BY decile''')
        self.assertEqual(len(deciles['rows']), 10)
        self.assertEqual([row['n'] for row in deciles['rows']], [2] * 10)
        monthly = run_query(self.service, 1, str(path), '''
            SELECT DATE_TRUNC('month', TRY_CAST(event_time AS TIMESTAMP)) AS month,
                   COUNT(*) AS n FROM records GROUP BY 1 ORDER BY 1''')
        self.assertEqual([row['n'] for row in monthly['rows']], [10, 10])
        custom = run_query(self.service, 1, str(path), '''
            SELECT DATE_TRUNC('month', TRY_STRPTIME(custom_time, '%Y/%m/%d')) AS month,
                   COUNT(*) AS n FROM records GROUP BY 1 ORDER BY 1''')
        self.assertEqual([row['n'] for row in custom['rows']], [10, 10])
        cutoffs = run_query(self.service, 1, str(path), '''
            SELECT QUANTILE_CONT(score, 0.1) AS p10,
                   QUANTILE_CONT(score, 0.9) AS p90 FROM records''')
        self.assertAlmostEqual(cutoffs['rows'][0]['p10'], 2.9)
        self.assertAlmostEqual(cutoffs['rows'][0]['p90'], 18.1)

    def test_nested_json_score_deciles_require_separate_window_stage(self):
        path = self.root / 'nested-scores.jsonl'
        path.write_text(''.join(json.dumps({
            '__mx_propella4b__': {'content_quality_score': index / 10}
        }) + '\n' for index in range(1, 21)), encoding='utf-8')
        invalid = '''WITH scored AS (
            SELECT TRY_CAST(__mx_propella4b__ ->> '$.content_quality_score' AS DOUBLE) AS score
            FROM records
        ) SELECT NTILE(10) OVER (ORDER BY score) AS decile,
                 COUNT(*) AS n FROM scored GROUP BY decile'''
        with self.assertRaisesRegex(ValueError, '先在 CTE 中计算分桶'):
            validate_sql(invalid)
        correct = '''WITH scored AS (
            SELECT TRY_CAST(__mx_propella4b__ ->> '$.content_quality_score' AS DOUBLE) AS score
            FROM records WHERE __mx_propella4b__ IS NOT NULL
        ), ranked AS (
            SELECT score, NTILE(10) OVER (ORDER BY score) AS decile
            FROM scored WHERE score IS NOT NULL
        ) SELECT decile, COUNT(*) AS n, MIN(score) AS low, MAX(score) AS high
          FROM ranked GROUP BY decile ORDER BY decile'''
        result = run_query(self.service, 1, str(path), correct)
        self.assertEqual(len(result['rows']), 10)
        self.assertEqual([row['n'] for row in result['rows']], [2] * 10)

    def test_documented_slm_queries_execute(self):
        path = self.root / 'slm.jsonl'
        path.write_text(''.join(json.dumps({
            'language': 'zh' if index % 2 else 'en',
            'content': 'same text' if index % 3 else '',
            'score': index / 10,
            'event_time': f'2026-{1 if index <= 10 else 2:02d}-01',
            'inconsistency_details': json.dumps({'inconsistency_type': 'none'}),
            '__mx_propella4b__': {'content_quality_score': index / 10},
            '__dj__stats__': {'has_inconsistency': index % 2 == 0,
                             'llm_perplexity': index * 5},
            'tags': ['math'] if index % 2 else ['code'],
            'source': 'web' if index % 2 else 'book',
        }) + '\n' for index in range(1, 21)), encoding='utf-8')
        docs = (Path(__file__).resolve().parents[1] / 'docs' /
                'sql-exploration-examples.md').read_text(encoding='utf-8')
        queries = re.findall(r'```sql\n(.*?)\n```', docs, flags=re.S)
        self.assertGreaterEqual(len(queries), 8)
        for query in queries:
            with self.subTest(sql=query[:70]):
                result = run_query(self.service, 1, str(path), query)
                self.assertIn('rows', result)

    def test_advertised_function_aliases_pass_validation(self):
        expressions = (
            "DATE_PART('year', event_time)", "STRFTIME(event_time, '%Y-%m')",
            'ARRAY_LENGTH(tags)', "LIST_CONTAINS(tags, 'math')",
            "STRING_SPLIT(content, ' ')", "REGEXP_MATCHES(content, 'x')",
            "REGEXP_EXTRACT(content, '(x)', 1)",
            "REGEXP_REPLACE(content, 'x', 'y')",
            "APPROX_COUNT_DISTINCT(content)", 'APPROX_QUANTILE(score, 0.5)',
            "JSON_EXTRACT_STRING(details, '$.x')", 'JSON_ARRAY_LENGTH(details)',
            'JSON_TYPE(details)', 'JSON_VALID(details)', 'MD5(content)',
            'LAG(score) OVER (ORDER BY score)',
        )
        for expression in expressions:
            with self.subTest(expression=expression):
                self.assertTrue(validate_sql(f'SELECT {expression} FROM records'))

    def test_aggregate_chart_type_comes_from_model(self):
        with patch('app.sql_exploration.group_completion', return_value=('pie', 'model')):
            result = run_query(self.service, 1, str(self.root),
                               'SELECT category, count(*) AS total FROM records GROUP BY category',
                               group_id=5)
        self.assertEqual(result['chart'], 'pie')

    def test_generation_failure_logs_stage_and_trace_without_path(self):
        with patch('app.sql_exploration.group_completion', side_effect=RuntimeError('endpoint offline')) as request:
            with self.assertLogs('atlas.diagnostics', level='INFO') as captured:
                with self.assertRaisesRegex(RuntimeError, 'endpoint offline'):
                    generate_sql(self.service, 1, str(self.root), '统计数量', 5,
                                 trace_id='trace12345')
        joined = '\n'.join(captured.output)
        self.assertIn('trace=trace12345', joined)
        self.assertIn('stage=endpoint', joined)
        self.assertNotIn(str(self.root), joined)
        self.assertNotIn('max_attempts', request.call_args.kwargs)

    def test_generation_error_codes_are_actionable(self):
        self.assertEqual(_generation_error_code('target', ValueError('目标包含超过 256 个可查询文件')),
                         'too_many_files')
        self.assertEqual(_generation_error_code('endpoint', RuntimeError('Endpoint HTTP 503: unavailable')),
                         'http_503')
        self.assertEqual(_generation_error_code('endpoint', RuntimeError('TimeoutError: timed out')),
                         'endpoint_timeout')

    def test_directory_above_old_file_limit_can_generate_and_query(self):
        for index in range(260):
            (self.root / f'bulk-{index:04}.jsonl').write_text('{"kind":"bulk"}\n', encoding='utf-8')
        with patch('app.sql_exploration.group_completion', return_value=(
                'SELECT count(*) AS total FROM records', 'model')):
            sql = generate_sql(self.service, 1, str(self.root), '统计条数', 5)
        result = run_query(self.service, 1, str(self.root), sql)
        self.assertEqual(result['file_count'], 263)
        self.assertEqual(result['rows'], [{'total': 263}])

    def test_json_schema_combines_fields_from_separate_files(self):
        folder = self.root / 'mixed'
        folder.mkdir()
        (folder / 'a.jsonl').write_text('{"first":1}\n', encoding='utf-8')
        (folder / 'b.jsonl').write_text('{"second":"ok"}\n', encoding='utf-8')
        result = run_query(self.service, 1, str(folder),
                           'SELECT count(first) AS first_count, count(second) AS second_count FROM records')
        self.assertEqual(result['rows'], [{'first_count': 1, 'second_count': 1}])

    def test_json_array_file_is_read_as_records(self):
        path = self.root / 'array.json'
        path.write_text('[{"value":1},{"value":2}]', encoding='utf-8')
        result = run_query(self.service, 1, str(path), 'SELECT sum(value) AS total FROM records')
        self.assertEqual(result['rows'], [{'total': 3}])

    def test_only_leaf_data_directory_is_accepted(self):
        nested = self.root / 'nested'
        nested.mkdir()
        (nested / 'part.jsonl').write_text('{"value":1}\n', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, '叶子目录'):
            preview_target(self.service, 1, str(self.root))
        (nested / 'note.txt').write_text('note', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, '仅含数据文件'):
            preview_target(self.service, 1, str(nested))

    def test_preview_and_query_share_sampled_scope(self):
        with patch('app.sql_exploration.MAX_INPUT_BYTES', 60):
            preview = preview_target(self.service, 1, str(self.root))
            result = run_query(self.service, 1, str(self.root),
                               'SELECT count(*) AS total FROM records')
            with patch('app.sql_exploration.group_completion', return_value=(
                    'SELECT count(*) AS total FROM records', 'model')) as model:
                generate_sql(self.service, 1, str(self.root), '统计数量', 5)
        self.assertEqual(preview['file_count'], result['file_count'])
        self.assertTrue(result['sampled'])
        self.assertIn('统计结果仅代表所选文件', result['scope_notice'])
        self.assertIn('query_scope', model.call_args.args[4][1]['content'])

    def test_oversized_first_file_is_queried_alone(self):
        first = self.root / 'part-1.jsonl'
        with patch('app.sql_exploration.MAX_INPUT_BYTES', 1):
            single = run_query(self.service, 1, str(first),
                               'SELECT COUNT(*) AS total FROM records')
            directory = run_query(self.service, 1, str(self.root),
                                  'SELECT COUNT(*) AS total FROM records')
            preview = preview_target(self.service, 1, str(self.root))
        self.assertEqual(single['rows'][0]['total'], 1)
        self.assertEqual(directory['rows'][0]['total'], 1)
        self.assertEqual(directory['file_count'], 1)
        self.assertTrue(directory['sampled'])
        self.assertEqual(preview['file_count'], 1)
        self.assertIn('单次查询限时 30 秒', directory['scope_notice'])
        self.assertIn('结果不代表整个目录', directory['scope_notice'])

    def test_ai_prompt_includes_one_bounded_sample_row(self):
        path = self.root / 'long.jsonl'
        path.write_text(json.dumps({'category': 'sample', 'text': 'x' * 1500}) + '\n' +
                        json.dumps({'category': 'second', 'text': 'SECOND_ROW'}) + '\n',
                        encoding='utf-8')
        with patch('app.sql_exploration.group_completion', return_value=(
                'SELECT count(*) AS total FROM records', 'model')) as model:
            generate_sql(self.service, 1, str(path), '统计数量', 5)
        payload = json.loads(model.call_args.args[4][1]['content'])
        sample = payload['schema_sample']
        self.assertIn('text', sample['columns'])
        self.assertEqual(sample['sample_row']['category'], 'sample')
        self.assertTrue(sample['sample_row']['text'].endswith('[已截断]'))
        self.assertNotIn('SECOND_ROW', model.call_args.args[4][1]['content'])
