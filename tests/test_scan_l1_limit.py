import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.config import Config
from app.database import Database
from app.scan_assist import score_dataset_directories
from app.scanner import Node, limit_l1_descendants, scan_root
from app.services import PlatformService


class L1LimitTests(unittest.TestCase):
    def test_scan_stdout_stage_logs_do_not_guess_walk_percentage(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / 'datasets'
            dataset = root / 'small'
            dataset.mkdir(parents=True)
            (dataset / 'part.jsonl').write_text('{"text":"sample"}')
            config = Config(base, base / 'db.sqlite3', base / 'users', '127.0.0.1',
                            8790, 300, 60, 65536, 65536, (str(root),), '', '', 30)
            service = PlatformService(Database(config.database), config)
            user_id = service.register('user', 'strong-password-123')
            with self.assertLogs('atlas.diagnostics', level='INFO') as captured:
                service.scan(user_id)
            logs = '\n'.join(captured.output)
            self.assertIn('stage=目录遍历 stage_index=1/3 stage_percent=未知', logs)
            self.assertIn('remaining_stages=L1 子集评分（超限时）→注册写入', logs)
            self.assertIn('stage=注册写入 stage_index=3/3 stage_percent=100.0%', logs)

    def test_scores_choose_highest_and_keep_ancestors(self):
        root = Path('/scan')
        l1 = Node(root / 'dataset', 1)
        parent = Node(l1.path / 'branch', 2)
        child = Node(parent.path / 'valuable', 3)
        other = Node(l1.path / 'other', 2)
        items = [(l1, 'auto'), (parent, 'auto'), (child, 'auto'), (other, 'auto')]
        selected, reports = limit_l1_descendants(
            items, lambda nodes: {str(node.path):
                                  {parent.path: .1, child.path: .9, other.path: .5}[node.path]
                                  for node in nodes}, maximum=2)
        self.assertEqual({node.path for node, _ in selected},
                         {l1.path, parent.path, child.path})
        self.assertEqual(reports[0]['selected'], 2)

    def test_whitelist_wins_even_above_limit(self):
        l1 = Node(Path('/scan/dataset'), 1)
        required = [Node(l1.path / f'allow-{index}', 2) for index in range(3)]
        optional = Node(l1.path / 'other', 2)
        items = [(l1, 'auto')] + [(node, 'allow') for node in required] + [(optional, 'auto')]
        selected, reports = limit_l1_descendants(
            items, lambda nodes: self.fail('白名单已超过限额时不应请求 LLM'), maximum=2)
        self.assertEqual(len(selected), 4)
        self.assertTrue(reports[0]['whitelist_over_limit'])

    def test_over_limit_without_scorer_preserves_registered_root(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / 'datasets'
            l1 = root / 'large'
            for index in range(301):
                directory = l1 / f'subset-{index:03d}'
                directory.mkdir(parents=True)
                (directory / 'part.jsonl').write_text(json.dumps({'x': index}))
            config = Config(base, base / 'db.sqlite3', base / 'users', '127.0.0.1',
                            8790, 300, 60, 65536, 65536, (str(root),), '', '', 30)
            service = PlatformService(Database(config.database), config)
            user_id = service.register('user', 'strong-password-123')
            root_id = next(row['id'] for row in service.roots(user_id)
                           if row['path'] == str(root.resolve()))
            with self.assertRaisesRegex(ValueError, 'Endpoint Group'):
                scan_root(service.db, user_id, root_id, str(root), 60)
            self.assertFalse(service.datasets(user_id))

            allow = l1 / 'subset-300'
            service.add_rule(user_id, str(allow), 'allow')
            scores = lambda nodes: {str(node.path): float(node.path.name == 'subset-000')
                                    for node in nodes}
            result = scan_root(service.db, user_id, root_id, str(root), 60,
                               candidate_scorer=scores)
            paths = {item['path'] for item in service.datasets(user_id)}
            self.assertEqual(result['datasets'], 301)
            self.assertIn(str(allow.resolve()), paths)
            self.assertIn(str((l1 / 'subset-000').resolve()), paths)

    def test_incomplete_llm_scores_fail_closed(self):
        node = Node(Path('/scan/large/subset'), 2)
        config = type('ConfigStub', (), {'max_llm_concurrency': 8,
                                         'vllm_timeout_seconds': 30})()
        with patch('app.scan_assist.group_parallelism', return_value=1), \
             patch('app.scan_assist.group_completion',
                   return_value=('{"scores":[]}', {})):
            with self.assertRaisesRegex(ValueError, '多次重试仍无效'):
                score_dataset_directories(None, config, 1, 2, [node])

    def test_score_request_keeps_full_paths_and_retries_missing_ids_only(self):
        nodes = [Node(Path(f'/private/root/large/subset-{index}'), 2)
                 for index in range(4)]
        config = type('ConfigStub', (), {'max_llm_concurrency': 8,
                                         'vllm_timeout_seconds': 30})()
        requests = []

        def completion(_db, _config, _user, _group, messages, **kwargs):
            rows = json.loads(messages[1]['content'])
            self.assertTrue(all(item['path'].startswith('/private/root/large/') for item in rows))
            response_format = kwargs['response_format']
            self.assertEqual(response_format['type'], 'json_schema')
            item_schema = response_format['json_schema']['schema']['properties']['scores']['items']
            self.assertEqual(set(item_schema['properties']['id']['enum']),
                             {item['id'] for item in rows})
            requests.append(rows)
            chosen = rows[:2] if len(requests) == 1 else rows
            return json.dumps({'scores': [
                {'id': item['id'], 'score': 0.75} for item in chosen]}), {}

        with patch('app.scan_assist.group_parallelism', return_value=1), \
             patch('app.scan_assist.group_completion', side_effect=completion):
            scores = score_dataset_directories(None, config, 1, 2, nodes)
        self.assertEqual(set(scores), {str(node.path) for node in nodes})
        self.assertEqual(len(requests), 2)
        self.assertEqual(len(requests[0]), 4)
        self.assertEqual(len(requests[1]), 2)
        self.assertTrue(all(isinstance(item['id'], int) for item in requests[0]))
        self.assertEqual({item['path'] for item in requests[0]},
                         {str(node.path) for node in nodes})

    def test_score_request_splits_persistently_bad_batch(self):
        nodes = [Node(Path(f'/scan/large/subset-{index}'), 2) for index in range(4)]
        config = type('ConfigStub', (), {'max_llm_concurrency': 8,
                                         'vllm_timeout_seconds': 30})()
        sizes = []

        def completion(_db, _config, _user, _group, messages, **_kwargs):
            rows = json.loads(messages[1]['content'])
            sizes.append(len(rows))
            valid = rows if len(rows) == 1 else []
            return json.dumps({'scores': [
                {'id': item['id'], 'score': 0.5} for item in valid]}), {}

        with patch('app.scan_assist.group_parallelism', return_value=1), \
             patch('app.scan_assist.group_completion', side_effect=completion):
            scores = score_dataset_directories(None, config, 1, 2, nodes)
        self.assertEqual(len(scores), 4)
        self.assertIn(4, sizes)
        self.assertIn(2, sizes)
        self.assertIn(1, sizes)

    def test_whitelist_inside_denied_and_skipped_directory_is_discovered(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / 'datasets'
            allowed = root / 'large' / 'tmp' / 'chosen'
            denied_sibling = root / 'large' / 'tmp' / 'excluded'
            allowed.mkdir(parents=True)
            denied_sibling.mkdir()
            (allowed / 'part.jsonl').write_text('{"text":"kept"}')
            (denied_sibling / 'part.jsonl').write_text('{"text":"hidden"}')
            config = Config(base, base / 'db.sqlite3', base / 'users', '127.0.0.1',
                            8790, 300, 60, 65536, 65536, (str(root),), '', '', 30)
            service = PlatformService(Database(config.database), config)
            user_id = service.register('user', 'strong-password-123')
            service.add_rule(user_id, str(root / 'large' / 'tmp'), 'deny')
            service.add_rule(user_id, str(allowed), 'allow')
            root_id = next(row['id'] for row in service.roots(user_id)
                           if row['path'] == str(root.resolve()))
            scan_root(service.db, user_id, root_id, str(root), 60)
            paths = {item['path'] for item in service.datasets(user_id)}
            self.assertIn(str(allowed.resolve()), paths)
            self.assertNotIn(str(denied_sibling.resolve()), paths)


if __name__ == '__main__':
    unittest.main()
