from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app import metadata
from app.config import Config
from app.metadata import (_estimated_tokens, _messages, _prompt_component_tokens,
                          _open_label_candidates, metadata_input_token_budget)
from app.metadata_schema import load_metadata_spec


class MetadataBudgetTests(unittest.TestCase):
    def setUp(self):
        project = Path(__file__).resolve().parents[1]
        self.config = Config(project, project / 'data' / 'test.sqlite3', project / 'data' / 'users',
                             '127.0.0.1', 8790, 300, 60, 65536, 65536, (), '', '', 30)
        self.schema, self.prompts = load_metadata_spec(self.config)

    def test_sixteen_k_window_keeps_output_reserve(self):
        self.assertEqual(metadata_input_token_budget(self.config), 3300)
        upgraded = SimpleNamespace(vllm_context_window_tokens=16384)
        self.assertEqual(metadata_input_token_budget(upgraded), 10000)
        self.assertGreaterEqual(upgraded.vllm_context_window_tokens -
                                metadata_input_token_budget(upgraded), 6000)

    def test_open_label_candidates_are_user_scoped_bounded_and_in_prompt(self):
        rows = [
            {'tags_json': '{"source_organization":["FineWeb"],"dataset_series":["Series A"]}'},
            {'tags_json': '{"source_organization":["FineWeb","fineweb"],"license":["MIT"]}'},
        ]
        class FakeDb:
            active_path = Path('/tmp/open-label-candidates-test.sqlite3')
            in_memory = True
            def all(self, sql, params):
                self.assert_user = params[0]
                return rows
        db = FakeDb()
        candidates = _open_label_candidates(db, 17, self.schema)
        self.assertEqual(db.assert_user, 17)
        self.assertEqual(candidates['source_organization'], ['FineWeb'])
        self.assertEqual(candidates['dataset_series'], ['Series A'])
        pack = {'dataset_context': {'path': '/datasets/example', 'name': 'example', 'level': 1},
                'parent_context': [], 'readme_context': [],
                'structure_profile': {'fields': [], 'sample_scopes': []},
                'sample_context': [], 'rule_signals': {}, 'web_context': [],
                'open_label_candidates': candidates}
        messages, _ = _messages(self.schema, self.prompts, pack, token_budget=10000)
        self.assertIn('"FineWeb"', messages[1]['content'])
        self.assertIn('仅统一命名，非归属证据', messages[1]['content'])

    def test_final_prompt_can_use_larger_window_and_report_component_sizes(self):
        pack = {
            'dataset_context': {'path': '/datasets/' + '中' * 1400,
                                'name': 'long-context', 'level': 1},
            'parent_context': [], 'readme_context': [],
            'structure_profile': {'fields': [], 'sample_scopes': [], 'sampled_record_count': 2},
            'sample_context': [{'file': 'example.jsonl', 'record': {'text': '样本' * 100}}],
            'rule_signals': {}, 'web_context': [],
        }
        with self.assertRaisesRegex(ValueError, '估算 .* token / 预算 3300 token'):
            _messages(self.schema, self.prompts, pack, token_budget=3300)
        messages, sent = _messages(self.schema, self.prompts, pack, token_budget=10000)
        self.assertLessEqual(_estimated_tokens(''.join(part['content'] for part in messages)), 10000)
        self.assertTrue(sent['sample_context'])
        parts = _prompt_component_tokens(self.schema, self.prompts, pack)
        self.assertGreater(parts['dataset'], 1000)
        self.assertGreater(parts['labels'], 500)
        self.assertGreater(parts['system'], 500)

    def test_oversized_callback_gets_first_uncut_prompt_only(self):
        pack = {
            'dataset_context': {'path': '/datasets/' + '中' * 1400, 'name': 'large', 'level': 1},
            'parent_context': [], 'readme_context': [],
            'structure_profile': {'fields': [], 'sample_scopes': [], 'sampled_record_count': 1},
            'sample_context': [{'file': 'example.jsonl', 'record': {'text': '样本' * 100}}],
            'rule_signals': {}, 'web_context': [],
        }
        observed = []
        with self.assertRaises(ValueError):
            _messages(self.schema, self.prompts, pack, token_budget=3300,
                      oversized=lambda messages, budget: observed.append((messages, budget)))
        self.assertEqual(len(observed), 1)
        self.assertEqual(observed[0][1], 3300)
        self.assertIn('example.jsonl', observed[0][0][1]['content'])

    def test_structure_only_evidence_is_trimmed_to_eight_k_budget(self):
        evidence = {'directories': [f'pipeline-step-{index}-' + 'x' * 90 for index in range(20)],
                    'data_files': [{'path': f'part-{index}-' + 'x' * 90 + '.jsonl',
                                    'format': 'jsonl'} for index in range(12)],
                    'data_files_observed': 12, 'files_observed': 12,
                    'entries_examined': 32, 'truncated': False, 'errors': []}
        pack = {'dataset_context': {'path': '/datasets/processed', 'name': 'processed', 'level': 2},
                'parent_context': [], 'readme_context': [],
                'structure_profile': {'fields': [], 'sample_scopes': [],
                                      'directory_evidence': evidence, 'sampled_record_count': 0},
                'sample_context': [], 'rule_signals': {}, 'web_context': []}
        messages, sent = _messages(self.schema, self.prompts, pack, token_budget=3300)
        self.assertLessEqual(_estimated_tokens(''.join(part['content'] for part in messages)), 3300)
        self.assertGreaterEqual(sent['structure_profile']['directory_evidence']['data_files_observed'], 1)
        self.assertEqual(len(evidence['directories']), 20)  # Prompt trimming must not mutate the source pack.

    def test_raw_prompt_log_is_capped_and_deduplicated(self):
        messages = [{'role': 'user', 'content': 'private sample 1'}]
        with patch.object(metadata, '_oversize_prompt_log_count', 0), \
             patch.object(metadata, '_oversize_prompt_log_hashes', set()), \
             patch.object(metadata.diagnostic_logger, 'warning') as warning:
            for index in range(4):
                metadata._log_oversize_prompt(
                    [{'role': 'user', 'content': f'private sample {index}'}],
                    limit=2, user_id=1, job_id=2, dataset_id=index, stage='test',
                    reason='test', token_budget=1000)
            metadata._log_oversize_prompt(messages, limit=2, user_id=1, job_id=2,
                                          dataset_id=1, stage='test', reason='test', token_budget=1000)
            self.assertEqual(warning.call_count, 2)


if __name__ == '__main__':
    unittest.main()
