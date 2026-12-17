import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.config import Config
from app.database import Database
from app.services import PlatformService
from app.discovery_agent import run_agent, apply_proposal, validate_proposal


class DiscoveryAgentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        root = base / 'datasets'
        (root / 'corpus').mkdir(parents=True)
        (root / 'corpus' / 'train.jsonl').write_text('{"text":"法律问答"}\n', encoding='utf-8')
        config = Config(base, base / 'db.sqlite3', base / 'users', '127.0.0.1', 8790, 300, 60,
                        65536, 65536, (str(root),), '', '', 30)
        self.service = PlatformService(Database(config.database), config)
        self.uid = self.service.register('alice', 'strong-password-123')
        self.other = self.service.register('bob_1', 'strong-password-123')
        self.service.scan(self.uid)
        self.dataset = self.service.datasets(self.uid)[0]

    def completion(self, actions):
        return patch('app.discovery_agent.group_completion', side_effect=[
            (json.dumps(a, ensure_ascii=False), 'mock') for a in actions])

    def test_query_inspect_propose_then_atomic_save(self):
        i = self.dataset['id']
        with self.completion([
            {'tool': 'search', 'args': {}},
            {'tool': 'inspect', 'args': {'dataset_ids': [i]}},
            {'tool': 'groups', 'args': {}},
            {'answer': '建议查看这个候选', 'dataset_ids': [i],
             'proposal': {'dataset_ids': [i], 'new_group_name': '训练候选'}}]):
            result = run_agent(self.service, self.uid, 1, '找训练数据并加入训练候选', [])
        self.assertEqual(result['dataset_ids'], [i])
        self.assertEqual(len(result['events']), 3)
        self.assertFalse(self.service.groups(self.uid))
        saved = apply_proposal(self.service, self.uid, result['proposal'])
        self.assertEqual(saved['added'], 1)
        again = apply_proposal(self.service, self.uid, result['proposal'])
        self.assertEqual(again['added'], 0)
        self.assertEqual(len(self.service.groups(self.uid)), 1)

    def test_cross_user_and_invalid_id_never_write(self):
        i = self.dataset['id']
        with self.service.db.connect() as conn:
            conn.execute('DELETE FROM user_root_permissions WHERE user_id=?', (self.other,))
        with self.assertRaises(ValueError):
            apply_proposal(self.service, self.other, {'dataset_ids': [i], 'new_group_name': '非法'})
        with self.assertRaises(ValueError):
            apply_proposal(self.service, self.uid, {'dataset_ids': [i, -1], 'new_group_name': '非法'})
        self.assertFalse(self.service.groups(self.uid))
        gid = self.service.create_group(self.other, '私人组')
        with self.assertRaises(ValueError):
            apply_proposal(self.service, self.uid, {'dataset_ids': [i], 'group_id': gid})

    def test_no_results_then_broader_query(self):
        i = self.dataset['id']
        with self.completion([
            {'tool': 'search', 'args': {'query': 'not-present'}},
            {'tool': 'search', 'args': {}},
            {'answer': '条件需进一步确认', 'dataset_ids': [i]}]) as completion:
            result = run_agent(self.service, self.uid, 1, '找训练数据', [])
        self.assertEqual(completion.call_count, 3)
        self.assertEqual(result['dataset_ids'], [i])

    def test_web_disabled_and_hallucinated_id_recover(self):
        with self.completion([
            {'tool': 'web', 'args': {'query': 'SFT dataset format'}},
            {'answer': '虚构', 'dataset_ids': [-99]},
            {'answer': '请提供具体训练目标', 'dataset_ids': []}]), patch('app.discovery_agent.search_web') as web:
            result = run_agent(self.service, self.uid, 1, '需要什么数据', [], allow_web=False)
        web.assert_not_called()
        self.assertEqual(len(result['events']), 2)
        self.assertFalse(result['dataset_ids'])

    def test_previous_recommendations_remain_addressable(self):
        i = self.dataset['id']
        with self.completion([{'answer': '准备添加', 'dataset_ids': [i],
                              'proposal': {'dataset_ids': [i], 'new_group_name': '候选'}}]):
            result = run_agent(self.service, self.uid, 1, '把刚才那个加入候选',
                               [{'role': 'assistant', 'content': '推荐这个', 'dataset_ids': [i]}])
        self.assertEqual(result['proposal']['dataset_ids'], [i])

    def test_ambiguous_group_requires_id(self):
        with self.assertRaises(ValueError):
            validate_proposal({'dataset_ids': [1], 'new_group_name': '同名'}, {1},
                              [{'id': 1, 'name': '同名'}, {'id': 2, 'name': '同名'}])

    def test_model_timeout_preserves_candidates(self):
        with patch('app.discovery_agent.group_completion', side_effect=[
            (json.dumps({'tool': 'search', 'args': {}}), 'mock'), RuntimeError('timeout')]):
            result = run_agent(self.service, self.uid, 1, '查找数据', [])
        self.assertEqual(result['dataset_ids'], [self.dataset['id']])
        self.assertIn('timeout', result['content'])
        self.assertIsNone(result['proposal'])

    def test_web_sources_are_returned(self):
        source = {'title': 'Training guide', 'url': 'https://example.org/guide', 'snippet': 'format'}
        with self.completion([{'tool': 'web', 'args': {'query': 'SFT format'}},
                              {'answer': '参考资料', 'dataset_ids': []}]), \
                patch('app.discovery_agent.search_web', return_value=[source]):
            result = run_agent(self.service, self.uid, 1, '查询格式要求', [])
        self.assertEqual(result['sources'], [source])

    def test_explicit_existing_target_gets_reviewable_plan(self):
        gid = self.service.create_group(self.uid, '实验组')
        i = self.dataset['id']
        with self.completion([{'tool': 'search', 'args': {}},
                              {'answer': '是否生成清单？', 'dataset_ids': [i]}]):
            result = run_agent(self.service, self.uid, 1, '将候选加入实验组', [])
        self.assertEqual(result['proposal'], {'dataset_ids': [i], 'group_id': gid})
        self.assertEqual(self.service.groups(self.uid)[0]['items'], [])


if __name__ == '__main__':
    unittest.main()
