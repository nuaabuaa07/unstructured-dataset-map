from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.config import Config
from app.database import Database
from app.dataset_filters import search_hit
from app.exploration_logic import matches_filters
from app.services import PlatformService


class DatasetNameTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        root = base / 'datasets'
        dataset = root / 'legal_qa'
        dataset.mkdir(parents=True)
        (dataset / 'part.jsonl').write_text('{"question":"example"}\n', encoding='utf-8')
        config = Config(base, base / 'db.sqlite3', base / 'users', '127.0.0.1', 8790,
                        300, 60, 65536, 65536, (str(root),), '', '', 30)
        self.service = PlatformService(Database(config.database), config)
        self.user_id = self.service.register('names_user', 'strong-password-123')
        self.service.scan(self.user_id)
        self.dataset = self.service.datasets(self.user_id)[0]
        self.group_id = self.service.save_endpoint_group(
            self.user_id, 'naming', 'test-model', '', ['http://localhost:8000/v1'])

    def test_registered_leaf_options_exclude_parents(self):
        dataset_id = self.dataset['id']
        with self.service.db.connect() as conn:
            conn.execute('UPDATE datasets SET direct_data_files=1 WHERE id=?', (dataset_id,))
        leaves = self.service.registered_leaf_search_options(self.user_id)
        self.assertEqual([item['id'] for item in leaves], [dataset_id])
        with self.service.db.connect() as conn:
            conn.execute('''INSERT INTO catalog_datasets(user_id,root_id,path,name,parent_id,level,direct_data_files)
                VALUES(?,?,?,?,?,?,?)''', (self.user_id, self.dataset['root_id'],
                                           self.dataset['path'] + '/child', 'child', dataset_id, 2, 1))
        self.assertEqual([item['name'] for item in self.service.registered_leaf_search_options(self.user_id)],
                         ['child'])

    def test_llm_saves_both_names_and_all_dataset_searches_match_chinese(self):
        answer = json.dumps({'names': [{'id': self.dataset['id'],
                                         'name': 'Legal QA Corpus',
                                         'name_zh': '法律问答语料'}]}, ensure_ascii=False)
        with patch('app.services.group_completion', return_value=(answer, 'test-model')) as completion:
            self.service.optimize_dataset_names(self.user_id, self.group_id)
        self.assertEqual(completion.call_args.kwargs['response_format']['type'], 'json_schema')
        saved = self.service.dataset(self.user_id, self.dataset['id'])
        self.assertEqual((saved['name'], saved['name_zh']), ('Legal QA Corpus', '法律问答语料'))
        self.assertEqual(len(self.service.datasets(self.user_id, '法律问答')), 1)
        self.assertTrue(search_hit(saved, '法律问答'))
        self.assertTrue(matches_filters(saved, {}, '法律问答'))
        self.assertEqual(self.service.datasets_for_exploration(self.user_id)[0]['name_zh'], '法律问答语料')
        raw = self.service.search_raw_tree(self.user_id, str(self.dataset['path']).rsplit('/', 1)[0],
                                           '法律问答')
        self.assertIn(self.dataset['path'], raw['paths'])
        exported = json.loads(self.service.export_registry(self.user_id))
        self.assertEqual(exported['datasets'][0]['name_zh'], '法律问答语料')
        with self.service.db.connect() as conn:
            conn.execute("UPDATE datasets SET name_zh='' WHERE id=?", (self.dataset['id'],))
        self.service.import_registry(self.user_id, json.dumps(exported).encode('utf-8'))
        self.assertEqual(self.service.dataset(self.user_id, self.dataset['id'])['name_zh'],
                         '法律问答语料')

    def test_existing_english_name_is_preserved_while_backfilling_chinese(self):
        with self.service.db.connect() as conn:
            conn.execute("UPDATE datasets SET name='Existing English',name_source='llm' WHERE id=?",
                         (self.dataset['id'],))
        answer = json.dumps({'names': [{'id': self.dataset['id'],
                                         'name': 'New English',
                                         'name_zh': '法律 QA 数据'}]}, ensure_ascii=False)
        with patch('app.services.group_completion', return_value=(answer, 'test-model')):
            self.service.scan(self.user_id, use_llm=True, group_id=self.group_id,
                              skip_existing=True)
        saved = self.service.dataset(self.user_id, self.dataset['id'])
        self.assertEqual(saved['name'], 'Existing English')
        self.assertEqual(saved['name_zh'], '法律 QA 数据')
        self.service.scan(self.user_id)
        self.assertEqual(self.service.dataset(self.user_id, self.dataset['id'])['name_zh'],
                         '法律 QA 数据')


if __name__ == '__main__':
    unittest.main()
