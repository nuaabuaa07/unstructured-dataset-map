from __future__ import annotations

import tempfile
import unittest
import json
from pathlib import Path

from app.config import load_config
from app.llm_groups import group_parallelism


class ConfigConcurrencyTests(unittest.TestCase):
    def test_yaml_concurrency_above_100_is_not_clamped(self):
        with tempfile.TemporaryDirectory() as temporary:
            config_path = Path(temporary) / 'config.yaml'
            config_path.write_text('vllm:\n  max_concurrency: 5000\n', encoding='utf-8')
            config = load_config(config_path)
        self.assertEqual(config.max_llm_concurrency, 5000)

    def test_minimum_concurrency_remains_one(self):
        with tempfile.TemporaryDirectory() as temporary:
            config_path = Path(temporary) / 'config.yaml'
            config_path.write_text('vllm:\n  max_concurrency: 0\n', encoding='utf-8')
            config = load_config(config_path)
        self.assertEqual(config.max_llm_concurrency, 1)

    def test_group_limit_is_address_count_when_yaml_limit_is_higher(self):
        class FakeDatabase:
            def one(self, _query, _args):
                return {'endpoints_json': json.dumps([f'https://endpoint-{index}.test'
                                                      for index in range(288)])}

        self.assertEqual(group_parallelism(FakeDatabase(), 1, 1, 5000), 288)


if __name__ == '__main__':
    unittest.main()
