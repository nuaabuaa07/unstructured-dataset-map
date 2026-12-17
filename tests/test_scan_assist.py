import json
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from app.scan_assist import _candidate_input, screen_candidates
from app.scanner import Node


class ScanAssistTests(unittest.TestCase):
    def test_candidate_preparation_reports_all_candidates_and_actual_send_count(self):
        nodes = [(Node(Path(f'/datasets/{index}'), 1), source)
                 for index, source in enumerate(('auto', 'allow', 'auto'))]
        config = type('ConfigStub', (), {'max_llm_concurrency': 1,
                                         'vllm_timeout_seconds': 30})()
        preparation = []
        detection = []
        with patch('app.scan_assist._candidate_input', side_effect=lambda node: (
                {'path': str(node.path), 'examples': [{'record': {'text': 'sample'}}]}
                if node.path.name == '0' else None)), \
             patch('app.scan_assist.group_parallelism', return_value=1), \
             patch('app.scan_assist.group_completion',
                   return_value=('{"decisions":[]}', 'model')):
            rejected, failures = screen_candidates(
                None, config, 1, 2, nodes, set(),
                progress=lambda done, total: detection.append((done, total)),
                prepare_progress=lambda done, total, ready: preparation.append(
                    (done, total, ready)))
        self.assertEqual((rejected, failures), ({}, 0))
        self.assertEqual(preparation, [(0, 3, 0), (3, 3, 1)])
        self.assertEqual(detection, [(0, 1), (1, 1)])

    def test_screen_request_uses_json_schema(self):
        node = Node(Path('/datasets/example'), 1)
        config = type('ConfigStub', (), {'max_llm_concurrency': 1,
                                         'vllm_timeout_seconds': 30})()
        payload = {'path': str(node.path), 'examples': [{'record': {'text': 'sample'}}]}
        with patch('app.scan_assist._candidate_input', return_value=payload), \
             patch('app.scan_assist.group_parallelism', return_value=1), \
             patch('app.scan_assist.group_completion',
                   return_value=('{"decisions":[]}', 'model')) as completion:
            rejected, failures = screen_candidates(None, config, 1, 2, [(node, 'auto')], set())
        self.assertEqual((rejected, failures), ({}, 0))
        response_format = completion.call_args.kwargs['response_format']
        self.assertEqual(response_format['type'], 'json_schema')
        schema = response_format['json_schema']['schema']
        self.assertEqual(schema['required'], ['decisions'])
        self.assertEqual(schema['properties']['decisions']['items']['properties']['verdict']['enum'],
                         ['keep', 'reject', 'uncertain'])

    def test_candidate_sample_decimal_is_json_serializable(self):
        node = Node(Path('/datasets/example'), 1)
        node.sample_paths = ['/datasets/example/part.parquet']
        node.formats = {'parquet'}
        sample = {'score': Decimal('0.123456789123456789'),
                  'nested': [Decimal('42.5')]}
        with patch('app.scan_assist.sample_file', return_value=([sample], {})):
            payload = _candidate_input(node)

        self.assertEqual(payload['examples'][0]['record']['score'], '0.123456789123456789')
        self.assertEqual(payload['examples'][0]['record']['nested'], ['42.5'])
        json.dumps([payload], ensure_ascii=False)

    def test_oversized_candidate_keeps_nested_sample_shape(self):
        node = Node(Path('/datasets/example'), 1)
        node.sample_paths = ['/datasets/example/part.jsonl']
        node.formats = {'jsonl'}
        sample = {f'field_{index}': {'nested': 'x' * 200} for index in range(30)}
        with patch('app.scan_assist.sample_file', return_value=([sample], '')):
            payload = _candidate_input(node)
        record = payload['examples'][0]['record']
        self.assertIn('field_0', record)
        self.assertIsInstance(record['field_0'], dict)
        self.assertNotIn('preview', record)
        self.assertLessEqual(len(json.dumps(record, ensure_ascii=False)), 900)


if __name__ == '__main__':
    unittest.main()
