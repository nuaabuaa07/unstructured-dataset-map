from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.metadata import (_compact_evidence, _evidence_chunks, _estimated_tokens,
                          _messages, _summarize_evidence)
from app.metadata_profile import _bounded_record, _readme_context, build_input_pack, summarize
from app.metadata_schema import load_metadata_spec
from app.readers import compact, sample_file


class _FakeDatabase:
    def one(self, query, parameters):
        if 'FROM roots' in query:
            return {'path': '/datasets'}
        return None


class MetadataSamplingTests(unittest.TestCase):
    def test_parquet_timestamp_sample_is_json_serializable(self):
        import pyarrow as pa
        import pyarrow.parquet as pq
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'timestamps.parquet'
            pq.write_table(pa.table({'created_at': [datetime(2026, 11, 18, 9, 30)],
                                     'nested': [[{'observed_at': datetime(2026, 11, 18, 10)}]]}), path)
            rows, _ = sample_file(path, limit=1)
            rendered = json.dumps(rows, ensure_ascii=False)
            self.assertIn('2026-11-18 09:30:00', rendered)
            self.assertIn('2026-11-18 10:00:00', rendered)

    def test_large_jsonl_random_miss_uses_bounded_prefix(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'large.jsonl'
            path.write_text('{"text":"first"}\n' + 'x' * 3000 + '\n', encoding='utf-8')
            with patch('app.readers.random.Random.randrange', return_value=1000):
                rows, scope = sample_file(path, limit=1, max_bytes=1000)
            self.assertEqual(rows[0]['text'], 'first')
            self.assertIn('回退读取文件前部', scope)

    def test_stale_sample_index_falls_back_to_bounded_directory_scan(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            data_file = root / 'train' / 'part.jsonl'
            data_file.parent.mkdir()
            data_file.write_text('{"text":"one"}\n{"text":"two"}\n', encoding='utf-8')
            dataset = {'path': str(root), 'name': 'set', 'level': 1,
                       'root_id': 1, 'user_id': 1, 'parent_id': None,
                       'readme_path': None, 'sample_paths': '[]', 'formats': '[]',
                       'file_count': 1, 'total_bytes': data_file.stat().st_size}
            pack = build_input_pack(_FakeDatabase(), SimpleNamespace(max_readme_bytes=65536), dataset)
            self.assertEqual(len(pack['sample_context']), 2)
            self.assertEqual(pack['structure_profile']['directory_evidence']['data_files_observed'], 1)
            self.assertIn('train', pack['structure_profile']['directory_evidence']['directories'])

    def test_unreadable_indexed_file_tries_other_directory_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            empty = root / 'empty.jsonl'
            empty.touch()
            usable = root / 'usable.jsonl'
            usable.write_text('{"text":"fallback"}\n', encoding='utf-8')
            dataset = {'path': str(root), 'name': 'set', 'level': 1,
                       'root_id': 1, 'user_id': 1, 'parent_id': None,
                       'readme_path': None, 'sample_paths': json.dumps([str(empty)]),
                       'formats': '[]', 'file_count': 2, 'total_bytes': usable.stat().st_size}
            pack = build_input_pack(_FakeDatabase(), SimpleNamespace(max_readme_bytes=65536), dataset)
            self.assertEqual(pack['sample_context'][0]['record']['text'], 'fallback')

    def test_large_field_preserves_both_ends_and_record_is_bounded(self):
        value = 'A' * 1000 + 'B' * 1000
        clipped = compact(value, max_chars=560)
        self.assertEqual(clipped['head'], 'A' * 200)
        self.assertEqual(clipped['tail'], 'B' * 200)
        self.assertEqual(clipped['length'], 2000)
        record = _bounded_record({'text': clipped})
        self.assertLessEqual(len(json.dumps(record, ensure_ascii=False)), 650)
        self.assertIn('A' * 50, json.dumps(record, ensure_ascii=False))
        self.assertIn('B' * 50, json.dumps(record, ensure_ascii=False))
        direct = summarize('A' * 1000 + 'B' * 1000)
        self.assertEqual(direct['head'], 'A' * 200)
        self.assertEqual(direct['tail'], 'B' * 200)
        two_fields = _bounded_record({'first': compact('A' * 5000, 560),
                                      'second': compact('B' * 5000, 560)})
        self.assertLessEqual(len(json.dumps(two_fields, ensure_ascii=False)), 650)
        self.assertIn('first', two_fields)
        self.assertIn('second', two_fields)
        self.assertIn('A' * 50, two_fields['first']['head'])
        self.assertIn('B' * 50, two_fields['second']['tail'])

    def test_wide_nested_record_keeps_json_shape(self):
        wide = {f'field_{index}': {'nested': 'x' * 200} for index in range(30)}
        bounded = _bounded_record(wide)
        self.assertIsInstance(bounded, dict)
        self.assertIn('field_0', bounded)
        self.assertIsInstance(bounded['field_0'], dict)
        self.assertNotIn('head', bounded)
        self.assertLessEqual(len(json.dumps(bounded, ensure_ascii=False)), 650)

    def test_at_most_three_samples_across_files(self):
        paths = [Path(f'/datasets/set/part-{index}.jsonl') for index in range(12)]
        dataset = {
            'path': '/datasets/set', 'name': 'set', 'level': 1,
            'root_id': 1, 'user_id': 1, 'parent_id': None,
            'readme_path': None, 'sample_paths': '[]', 'formats': '["jsonl"]',
            'file_count': 12, 'total_bytes': 1000,
        }
        calls = []

        def sample(path, limit, seed, max_bytes, compact_chars):
            calls.append((path, limit, compact_chars))
            return ([{'text': f'sample-{path.name}-{index}'} for index in range(limit)],
                    'random sample')

        with patch('app.metadata_profile._sample_paths', return_value=paths), \
             patch('app.metadata_profile.sample_file', side_effect=sample):
            pack = build_input_pack(_FakeDatabase(), SimpleNamespace(max_readme_bytes=65536), dataset)
        self.assertEqual(len(pack['sample_context']), 3)
        self.assertEqual(pack['structure_profile']['sampled_record_count'], 3)
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(limit == 1 and chars == 560 for _, limit, chars in calls))

    def test_one_file_can_contribute_three_and_long_evidence_splits(self):
        dataset = {
            'path': '/datasets/set', 'name': 'set', 'level': 1,
            'root_id': 1, 'user_id': 1, 'parent_id': None,
            'readme_path': None, 'sample_paths': '[]', 'formats': '["jsonl"]',
            'file_count': 1, 'total_bytes': 1000,
        }
        with patch('app.metadata_profile._sample_paths', return_value=[Path('/datasets/set/part.jsonl')]), \
             patch('app.metadata_profile.sample_file', return_value=([{'text': 'a'}, {'text': 'b'},
                                                                      {'text': 'c'}], 'random sample')) as sample:
            pack = build_input_pack(_FakeDatabase(), SimpleNamespace(max_readme_bytes=65536), dataset)
        self.assertEqual(sample.call_args.kwargs['limit'], 3)
        self.assertEqual(len(pack['sample_context']), 3)
        pack['readme_context'] = [{'path': '/datasets/set/README.md',
                                   'dataset_path': '/datasets/set', 'text': '长证据' * 3000}]
        chunks = _evidence_chunks(pack)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(_estimated_tokens(chunk['text']) <= 1800 for chunk in chunks
                            if chunk['source'] == 'readme'))

    def test_large_readme_is_read_to_config_limit_and_hierarchically_summarized(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            readme = root / 'README.md'
            readme.write_text('原始README证据' * 10000, encoding='utf-8')
            dataset = {'path': str(root), 'readme_path': str(readme),
                       'parent_id': None, 'user_id': 1}
            readmes = _readme_context(_FakeDatabase(),
                                      SimpleNamespace(max_readme_bytes=65536), dataset)
        self.assertEqual(len(readmes), 1)
        self.assertGreater(len(readmes[0]['text']), 24000)
        self.assertLessEqual(len(readmes[0]['text']), 65536)
        pack = {'dataset_context': {'path': dataset['path'], 'name': 'large', 'level': 1},
                'parent_context': [], 'readme_context': readmes,
                'structure_profile': {'fields': [], 'sample_scopes': [], 'sampled_record_count': 0},
                'sample_context': [], 'rule_signals': {}, 'web_context': []}
        chunks = _evidence_chunks(pack)
        self.assertGreater(len(chunks), 10)
        self.assertTrue(all(_estimated_tokens(chunk['text']) <= 1800 for chunk in chunks))
        self.assertEqual(chunks[0]['label'], f'README.md · 片段 1/{len(chunks)}')
        calls = []

        def fake_llm(messages, stage):
            calls.append((messages, stage))
            return '保留来源和质量信息的摘要。' * 15, 'test-model'

        notes = _compact_evidence(_summarize_evidence(chunks, fake_llm, None, None),
                                  fake_llm, None, None)
        self.assertTrue(any(stage.startswith('证据合并') for _, stage in calls))
        self.assertLessEqual(_estimated_tokens(json.dumps(notes, ensure_ascii=False)), 650)
        self.assertLessEqual(len(notes), 2)
        self.assertTrue(all(_estimated_tokens(''.join(part['content'] for part in messages)) < 3000
                            for messages, _ in calls))
        summarized_pack = {**pack, 'readme_context': [],
                           'sample_context': [{'file': note['label'], 'record': note['text']}
                                              for note in notes]}
        project = Path(__file__).resolve().parents[1]
        schema, prompts = load_metadata_spec(SimpleNamespace(project_dir=project))
        messages, _ = _messages(schema, prompts, summarized_pack, token_budget=10000)
        self.assertNotIn('原始README证据', messages[1]['content'])


if __name__ == '__main__':
    unittest.main()
