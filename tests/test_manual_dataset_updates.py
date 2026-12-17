from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.config import Config
from app.database import Database
from app.manual_datasets import search_registered_datasets, update_registered_dataset_info
from app.services import PlatformService


class RegisteredDatasetUpdateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        self.root = base / 'datasets'
        leaf = self.root / 'corpus' / 'data' / 'train'
        leaf.mkdir(parents=True)
        (leaf / 'part.jsonl').write_text(
            '\n'.join(json.dumps({'text': f'example {index}'}) for index in range(20)),
            encoding='utf-8')
        (self.root / 'corpus' / 'README.md').write_text('Test corpus', encoding='utf-8')
        config = Config(base, base / 'db.sqlite3', base / 'users', '127.0.0.1', 8790,
                        300, 60, 65536, 65536, (str(self.root),), '', '', 30)
        self.service = PlatformService(Database(config.database), config)
        self.alice = self.service.register('update_alice', 'strong-password-123')
        self.bob = self.service.register('update_bob', 'strong-password-123')

    def test_search_update_and_relocate_registration(self):
        self.service.scan(self.alice)
        items = self.service.datasets(self.alice)
        parent = next(row for row in items if row['name'] == 'corpus')

        matches = search_registered_datasets(self.service, self.alice, 'corpus')
        self.assertIn(parent['id'], {row['id'] for row in matches})
        self.assertIn(parent['id'], {row['id'] for row in
                                    search_registered_datasets(self.service, self.bob, 'corpus')})

        update_registered_dataset_info(
            self.service, self.alice, dataset_id=parent['id'], path=parent['path'],
            name='Curated Corpus', name_zh='精选语料', description='人工修订介绍')
        updated = self.service.dataset(self.alice, parent['id'])
        self.assertEqual((updated['name'], updated['name_zh'], updated['name_source']),
                         ('Curated Corpus', '精选语料', 'manual'))
        self.assertEqual(updated['description'], '人工修订介绍')
        self.service.scan(self.alice, skip_existing=False)
        self.assertEqual(self.service.dataset(self.alice, parent['id'])['name'], 'Curated Corpus')
        with patch('app.services.group_completion') as completion:
            self.service.optimize_dataset_names(self.alice, 999, dataset_ids={parent['id']})
        completion.assert_not_called()

        leaf = max(items, key=lambda row: row['level'])
        group_id = self.service.create_group(self.alice, 'Curated')
        self.service.add_group_item(self.alice, group_id, leaf['path'], 'dataset')
        old_path = Path(leaf['path'])
        new_path = old_path.with_name('renamed-' + old_path.name)
        old_path.rename(new_path)
        update_registered_dataset_info(
            self.service, self.alice, dataset_id=leaf['id'], path=str(new_path),
            name='Relocated Leaf', name_zh='迁移子集', description='迁移后的介绍')
        relocated = self.service.dataset(self.alice, leaf['id'])
        self.assertEqual(relocated['path'], str(new_path.resolve()))
        self.assertEqual(self.service.groups(self.alice)[0]['items'][0]['path'],
                         str(new_path.resolve()))
        with self.service.db.connect() as conn:
            conn.execute('DELETE FROM user_root_permissions WHERE user_id=?', (self.bob,))
        with self.assertRaises(ValueError):
            update_registered_dataset_info(
                self.service, self.bob, dataset_id=leaf['id'], path=str(new_path), name='越权修改')


if __name__ == '__main__':
    unittest.main()
