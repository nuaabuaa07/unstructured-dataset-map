from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.config import Config
from app.database import Database
from app.manual_datasets import save_manual_dataset
from app.services import PlatformService


class ManualLevelTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.root = base / 'datasets'
        (self.root / 'corpus' / 'data' / 'train').mkdir(parents=True)
        config = Config(base, base / 'db.sqlite3', base / 'users', '127.0.0.1',
                        8790, 300, 60, 65536, 65536, (str(self.root),), '', '', 30)
        self.service = PlatformService(Database(config.database), config)
        self.user = self.service.register('manual_levels', 'strong-password-123')
        self.root_id = self.service.roots(self.user)[0]['id']

    def register(self, path: Path) -> int:
        return save_manual_dataset(self.service, self.user, dataset_id=None,
                                   path=str(path), name=path.name, description='', tags={})

    def test_root_anchor_parent_levels_and_l4_leaf(self):
        corpus = self.root / 'corpus'
        data = corpus / 'data'
        train = data / 'train'
        with self.assertRaisesRegex(ValueError, 'L1 只能位于'):
            self.register(train)
        ids = [self.register(path) for path in (corpus, data, train)]
        self.assertEqual([self.service.dataset(self.user, item)['level'] for item in ids],
                         [1, 2, 3])

        non_leaf = train / 'non_leaf'
        (non_leaf / 'child').mkdir(parents=True)
        (non_leaf / 'data.jsonl').write_text('{"text":"example"}\n', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'L4 必须'):
            self.register(non_leaf)

        leaf = train / 'part'
        leaf.mkdir()
        (leaf / 'data.jsonl').write_text('{"text":"example"}\n', encoding='utf-8')
        l4 = self.register(leaf)
        self.assertEqual(self.service.dataset(self.user, l4)['parent_id'], ids[-1])
        save_manual_dataset(self.service, self.user, dataset_id=l4, path=str(leaf),
                            name='renamed', description='', tags={})
        nested = leaf / 'nested'
        nested.mkdir()
        with self.assertRaisesRegex(ValueError, '已是 L4'):
            self.register(nested)
        with self.assertRaisesRegex(ValueError, 'L4 必须'):
            save_manual_dataset(self.service, self.user, dataset_id=l4, path=str(leaf),
                                name='renamed', description='', tags={})

    def test_existing_descendant_blocks_new_parent(self):
        parent = self.root / 'corpus'
        child = parent / 'data'
        with self.service.db.connect() as conn:
            conn.execute('INSERT INTO catalog_datasets(user_id,root_id,path,name,level) VALUES(?,?,?,?,2)',
                         (self.user, self.root_id, str(child.resolve()), 'existing'))
        with self.assertRaisesRegex(ValueError, '已有已注册数据集'):
            self.register(parent)

    def test_skipped_physical_directories_do_not_consume_levels(self):
        corpus = self.root / 'corpus'
        deep = corpus / 'data' / 'train'
        l1 = self.register(corpus)
        l2 = self.register(deep)
        self.assertEqual(self.service.dataset(self.user, l2)['parent_id'], l1)
        self.assertEqual(self.service.dataset(self.user, l2)['level'], 2)


if __name__ == '__main__':
    unittest.main()
