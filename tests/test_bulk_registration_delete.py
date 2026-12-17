from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.config import Config
from app.database import Database
from app.manual_datasets import (delete_registered_dataset, delete_registered_datasets,
                                 registered_datasets_under_directory, save_manual_dataset)
from app.scanner import is_python_environment_path
from app.services import PlatformService


class BulkRegistrationDeleteTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        self.root = base / 'datasets'
        for folder in ('corpus/a', 'corpus/b', 'other'):
            directory = self.root / folder
            directory.mkdir(parents=True)
            (directory / 'data.jsonl').write_text('{"text":"sample"}\n')
        self.config = Config(base, base / 'db.sqlite3', base / 'users', '127.0.0.1',
                             8790, 300, 60, 65536, 65536, (str(self.root),), '', '', 30)
        self.service = PlatformService(Database(self.config.database), self.config)
        self.user = self.service.register('bulk_delete', 'strong-password-123')
        self.service.scan(self.user)

    def test_directory_scope_and_atomic_multi_delete(self):
        matches = registered_datasets_under_directory(self.service, self.user,
                                                        str(self.root / 'corpus'))
        self.assertEqual({Path(row['path']).name for row in matches}, {'corpus', 'a', 'b'})
        with self.assertRaises(ValueError):
            delete_registered_datasets(self.service, self.user,
                                       [matches[0]['id'], -123])
        self.assertEqual(len(registered_datasets_under_directory(
            self.service, self.user, str(self.root / 'corpus'))), 3)
        self.assertEqual(delete_registered_datasets(
            self.service, self.user, [row['id'] for row in matches]), 3)
        self.assertEqual(registered_datasets_under_directory(
            self.service, self.user, str(self.root / 'corpus')), [])
        self.assertTrue((self.root / 'corpus' / 'a' / 'data.jsonl').is_file())
        self.assertTrue(any(Path(row['path']).name == 'other'
                            for row in self.service.datasets(self.user)))

    def test_python_environment_path_is_not_registered_even_when_whitelisted(self):
        package = self.root / 'CMB_AILab' / 'data_juicer_venv' / 'lib' / 'python3.10' / \
            'site-packages' / 'hf_xet-1.6.0.dist-info' / 'sboms'
        package.mkdir(parents=True)
        (package / 'metadata.json').write_text('{"text":"package"}\n')
        self.assertTrue(is_python_environment_path(package))
        with self.assertRaisesRegex(ValueError, '虚拟环境'):
            save_manual_dataset(self.service, self.user, dataset_id=None,
                                path=str(package), name='package', description='', tags={})
        with self.service.db.connect() as conn:
            root_id = self.service.roots(self.user)[0]['id']
            conn.execute('''INSERT INTO catalog_datasets(user_id,root_id,path,name,level)
                VALUES(?,?,?,?,2)''', (self.user, root_id, str(package.resolve()), 'old-package'))
        self.service.add_rule(self.user, str(package), 'allow')
        self.service.scan(self.user)
        self.assertFalse(any(is_python_environment_path(Path(row['path']))
                             for row in self.service.datasets(self.user)))

    def test_deleting_parent_keeps_unselected_children(self):
        parent = next(row for row in self.service.datasets(self.user)
                      if Path(row['path']).name == 'corpus')
        self.assertEqual(delete_registered_datasets(self.service, self.user, [parent['id']]), 1)
        children = [row for row in self.service.datasets(self.user)
                    if Path(row['path']).parent == (self.root / 'corpus').resolve()]
        self.assertEqual(len(children), 2)
        self.assertTrue(all(row['parent_id'] is None and row['level'] == 1
                            for row in children))

    def test_legacy_blacklist_foreign_key_is_repaired(self):
        with sqlite3.connect(self.config.database) as conn:
            conn.execute('DROP TABLE quality_blacklist')
            conn.execute('''CREATE TABLE quality_blacklist (
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                dataset_id INTEGER NOT NULL REFERENCES datasets(id) ON DELETE CASCADE,
                failure_count INTEGER NOT NULL, last_error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(user_id,dataset_id))''')
        self.service = PlatformService(Database(self.config.database), self.config)
        with self.service.db.connect() as conn:
            target = next(row['table'] for row in conn.execute(
                'PRAGMA foreign_key_list(quality_blacklist)') if row['from'] == 'dataset_id')
        self.assertEqual(target, 'catalog_datasets')
        ids = [row['id'] for row in self.service.datasets(self.user)]
        delete_registered_dataset(self.service, self.user, ids[0])
        self.assertEqual(delete_registered_datasets(self.service, self.user, ids[1:]),
                         len(ids) - 1)


if __name__ == '__main__':
    unittest.main()
