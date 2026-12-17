"""Shared physical catalog and root-scoped account visibility."""

from __future__ import annotations

import tempfile
import unittest
import sqlite3
from dataclasses import replace
from pathlib import Path

from app.config import Config
from app.database import Database, SCHEMA
from app.services import PlatformService


class SharedCatalogTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        self.root = base / 'datasets'
        self.first = self.root / 'first'
        self.second = self.root / 'second'
        self.first.mkdir(parents=True)
        self.second.mkdir()
        (self.first / 'part.jsonl').write_text('{"text":"one"}\n', encoding='utf-8')
        (self.second / 'part.jsonl').write_text('{"text":"two"}\n', encoding='utf-8')
        self.config = replace(Config(base, base / 'db.sqlite3', base / 'artifacts',
                                     '127.0.0.1', 8790, 300, 60, 65536, 65536,
                                     (str(self.root),), '', '', 30),
                              management_password='admin-secret')
        self.db = Database(self.config.database)
        self.service = PlatformService(self.db, self.config)
        self.alice = self.service.register('alice', 'strong-password-123')
        self.bob = self.service.register('bob', 'strong-password-456')
        self.service.set_managed_root_permissions(
            self.alice, 1, self.alice, [str(self.root)], management_access=True)
        self.service.set_managed_root_permissions(
            self.alice, 1, self.bob, [str(self.root)], management_access=True)

    def test_one_physical_copy_is_visible_to_both_authorized_accounts(self) -> None:
        self.service.scan(self.alice, management_access=True)
        alice_rows = self.service.datasets(self.alice)
        bob_rows = self.service.datasets(self.bob)
        self.assertEqual({item['id'] for item in alice_rows},
                         {item['id'] for item in bob_rows})
        self.assertEqual(len(alice_rows), self.db.one(
            'SELECT COUNT(*) AS n FROM catalog_datasets')['n'])
        self.assertEqual(self.service.dashboard(self.alice)['dataset_count'],
                         self.service.dashboard(self.bob)['dataset_count'])
        self.service.scan(self.bob, management_access=True)
        self.assertEqual(len(alice_rows), self.db.one(
            'SELECT COUNT(*) AS n FROM catalog_datasets')['n'])
        restarted = PlatformService(Database(self.config.database), self.config)
        self.assertEqual({item['id'] for item in restarted.datasets(self.bob)},
                         {item['id'] for item in alice_rows})

    def test_revoke_and_child_grant_filter_every_shared_result(self) -> None:
        self.service.scan(self.alice, management_access=True)
        datasets = {item['path']: item for item in self.service.datasets(self.alice)}
        first = datasets[str(self.first.resolve())]
        second = datasets[str(self.second.resolve())]
        with self.db.connect() as conn:
            conn.execute("UPDATE catalog_datasets SET description='shared' WHERE id=?", (first['id'],))
            conn.execute('''INSERT INTO catalog_quality_results(
                user_id,dataset_id,recognizer,endpoint_group_id,model_name,result_kind)
                VALUES(?,?,'propella',1,'test','direct')''', (self.alice, first['id']))
            job = conn.execute('''INSERT INTO content_jobs(user_id,dataset_id,endpoint_group_id,
                sampling_method,sample_limit,status) VALUES(?,?,1,'file_prefix',1,'done')''',
                (self.alice, first['id'])).lastrowid
            conn.execute('''INSERT INTO catalog_content_results(user_id,dataset_id,job_id,
                sampling_method,sample_limit,sample_size,scanned_records,file_count,field_count,
                dataset_updated_at) VALUES(?,?,?,'file_prefix',1,1,1,1,1,'now')''',
                (self.alice, first['id'], job))
        self.assertEqual(self.service.dataset(self.bob, first['id'])['description'], 'shared')
        self.assertIsNotNone(self.service.content_result_overview(self.bob, first['id']))
        self.assertEqual(self.db.one('SELECT COUNT(*) AS n FROM quality_results WHERE user_id=?',
                                     (self.bob,))['n'], 1)
        group_id = self.service.create_group(self.bob, 'saved')
        self.service.add_group_item(self.bob, group_id, first['path'], 'dataset')
        self.service.set_managed_root_permissions(
            self.alice, 1, self.bob, [str(self.second)], management_access=True)
        self.assertEqual([item['id'] for item in self.service.datasets(self.bob)], [second['id']])
        self.assertEqual(self.service.dashboard(self.bob)['dataset_count'], 1)
        with self.assertRaises(ValueError):
            self.service.dataset(self.bob, first['id'])
        self.assertIsNone(self.service.content_result_overview(self.bob, first['id']))
        self.assertEqual(self.db.one('SELECT COUNT(*) AS n FROM quality_results WHERE user_id=?',
                                     (self.bob,))['n'], 0)
        self.assertEqual(self.service.groups(self.bob)[0]['items'], [])
        with self.assertRaises(PermissionError):
            self.service.resolve_user_path(self.bob, str(self.first))
        self.assertEqual(self.db.one('SELECT COUNT(*) AS n FROM catalog_datasets')['n'], 2)

    def test_shared_writes_require_management_session(self) -> None:
        with self.assertRaises(PermissionError):
            self.service.scan(self.bob)
        with self.assertRaises(PermissionError):
            self.service.enqueue_metadata(self.bob)
        with self.assertRaises(PermissionError):
            self.service.import_registry(self.bob, b'{}')
        self.service.scan(self.alice, management_access=True)
        item = self.service.datasets(self.bob)[0]
        with self.assertRaises(PermissionError):
            self.service.unregister_and_blacklist(self.bob, [item['id']])

    def test_new_account_starts_without_root_grants_in_managed_mode(self) -> None:
        newcomer = self.service.register('newcomer', 'strong-password-789')
        self.assertEqual(self.service.allowed_root_paths(newcomer), [])
        self.assertEqual(self.service.roots(newcomer), [])
        with self.assertRaises(PermissionError):
            self.service.add_root(newcomer, str(self.root))

    def test_one_accounts_blacklist_does_not_hide_shared_registration(self) -> None:
        self.service.scan(self.alice, management_access=True)
        original = {row['path'] for row in self.service.datasets(self.alice)}
        self.service.add_rule(self.bob, str(self.first), 'deny')
        self.service.scan(self.bob, management_access=True)
        self.assertEqual({row['path'] for row in self.service.datasets(self.alice)}, original)


class SharedMigrationTests(unittest.TestCase):
    def test_old_catalog_and_groups_are_cleared_once_while_accounts_remain(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'legacy.sqlite3'
            with sqlite3.connect(path) as conn:
                conn.executescript(SCHEMA)
                conn.execute("INSERT INTO users(id,username,password_hash) VALUES(1,'alice','hash')")
                conn.execute("INSERT INTO users(id,username,password_hash) VALUES(2,'bob','hash')")
                conn.execute("INSERT INTO roots(id,user_id,path) VALUES(1,1,'/datasets')")
                conn.execute("INSERT INTO roots(id,user_id,path) VALUES(2,2,'/datasets')")
                conn.execute("INSERT INTO datasets(user_id,root_id,path,name) "
                             "VALUES(1,1,'/datasets/one','first version')")
                conn.execute("INSERT INTO datasets(user_id,root_id,path,name) "
                             "VALUES(2,2,'/datasets/one','other version')")
                conn.execute("INSERT INTO groups(user_id,name) VALUES(1,'old group')")
            migrated = Database(path)
            self.assertEqual(migrated.one('SELECT COUNT(*) AS n FROM users')['n'], 2)
            self.assertEqual(migrated.one('SELECT COUNT(*) AS n FROM catalog_datasets')['n'], 0)
            self.assertEqual(migrated.one('SELECT COUNT(*) AS n FROM groups')['n'], 0)
            self.assertEqual(migrated.one('SELECT COUNT(*) AS n FROM user_root_permissions')['n'], 2)
            with migrated.connect() as conn:
                self.assertEqual(conn.execute('PRAGMA foreign_key_check').fetchall(), [])
            reopened = Database(path)
            self.assertEqual(reopened.one('SELECT COUNT(*) AS n FROM users')['n'], 2)


if __name__ == '__main__':
    unittest.main()
