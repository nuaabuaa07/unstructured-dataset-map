"""Administrator account maintenance and credential isolation."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from app.config import Config
from app.database import Database
from app.services import PlatformService


class UserManagementTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        config = Config(base, base / 'platform.sqlite3', base / 'users', '127.0.0.1', 8790,
                        300, 60, 65536, 65536, (), '', '', 30)
        self.db = Database(config.database)
        self.public = PlatformService(self.db, config)
        self.admin = PlatformService(self.db, replace(config, management_password='admin-secret'))
        self.alice = self.public.register('alice', 'alice-password-123')
        self.bob = self.public.register('bob_1', 'bob-password-123')

    def test_only_management_session_can_list_or_edit_users(self) -> None:
        with self.assertRaises(PermissionError):
            self.public.managed_users(self.alice, 1, management_access=True)
        with self.assertRaises(PermissionError):
            self.admin.managed_users(self.alice, 1)
        with self.assertRaises(PermissionError):
            self.admin.update_managed_user(self.alice, 1, self.bob,
                                           username='bob_2', management_access=False)
        with self.assertRaises(PermissionError):
            self.admin.managed_users(self.alice, 999, management_access=True)

    def test_list_exposes_status_but_never_password_hash(self) -> None:
        listing = self.admin.managed_users(self.alice, 1, management_access=True,
                                           query='bob', page_size=1)
        self.assertEqual(listing['total'], 1)
        self.assertEqual(listing['users'][0]['username'], 'bob_1')
        self.assertTrue(listing['users'][0]['password_set'])
        self.assertTrue(listing['users'][0]['password_updated_at'])
        self.assertNotIn('password_hash', listing['users'][0])
        self.assertNotIn('auth_version', listing['users'][0])

    def test_rename_and_reset_password_keep_user_data_and_revoke_old_session(self) -> None:
        with self.db.connect() as conn:
            conn.execute('INSERT INTO groups(user_id,name) VALUES(?,?)', (self.bob, 'saved'))
        result = self.admin.update_managed_user(self.alice, 1, self.bob,
                                                username='Bob.New', password='new-password-456',
                                                management_access=True)
        self.assertEqual(result['username'], 'bob.new')
        self.assertEqual(result['auth_version'], 2)
        self.assertTrue(result['password_changed'])
        self.assertIsNone(self.admin.login('bob_1', 'bob-password-123'))
        self.assertIsNone(self.admin.login('bob.new', 'bob-password-123'))
        self.assertEqual(self.admin.login('bob.new', 'new-password-456'), self.bob)
        self.assertEqual(self.db.one('SELECT user_id FROM groups WHERE name=?', ('saved',))['user_id'],
                         self.bob)
        with self.assertRaises(PermissionError):
            self.admin.managed_users(self.bob, 1, management_access=True)

    def test_duplicate_invalid_and_unchanged_credentials_are_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, '用户名已存在'):
            self.admin.update_managed_user(self.alice, 1, self.bob, username='alice',
                                           management_access=True)
        with self.assertRaisesRegex(ValueError, '用户名需为'):
            self.admin.update_managed_user(self.alice, 1, self.bob, username='bad name',
                                           management_access=True)
        with self.assertRaisesRegex(ValueError, '密码至少需要'):
            self.admin.update_managed_user(self.alice, 1, self.bob, username='bob_1',
                                           password='short', management_access=True)
        with self.assertRaisesRegex(ValueError, '均未修改'):
            self.admin.update_managed_user(self.alice, 1, self.bob, username='bob_1',
                                           management_access=True)
        self.assertEqual(self.admin.login('bob_1', 'bob-password-123'), self.bob)

    def test_existing_user_table_is_migrated_without_changing_password(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'legacy.sqlite3'
            with sqlite3.connect(path) as conn:
                conn.execute('''CREATE TABLE users(id INTEGER PRIMARY KEY,username TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)''')
                conn.execute("INSERT INTO users(username,password_hash) VALUES('legacy','hash')")
            migrated = Database(path)
            row = migrated.one('SELECT created_at,password_updated_at,auth_version FROM users WHERE id=1')
            self.assertEqual(row['password_updated_at'], row['created_at'])
            self.assertEqual(row['auth_version'], 1)

    def test_admin_root_grants_gate_configuration_and_visibility(self) -> None:
        base = self.db.path.parent
        permitted = base / 'permitted'
        restricted = base / 'restricted'
        permitted.mkdir()
        restricted.mkdir()
        (restricted / 'child').mkdir()
        with self.assertRaises(PermissionError):
            self.public.add_root(self.bob, str(permitted))
        granted = self.admin.set_managed_root_permissions(
            self.alice, 1, self.bob, [str(permitted), str(restricted)],
            management_access=True)
        self.assertEqual(len(granted), 2)
        self.public.add_root(self.bob, str(permitted))
        self.public.add_root(self.bob, str(restricted))
        self.assertEqual(len(self.public.roots(self.bob)), 2)
        self.admin.set_managed_root_permissions(
            self.alice, 1, self.bob, [str(permitted)], management_access=True)
        self.assertEqual([row['path'] for row in self.public.roots(self.bob)], [str(permitted.resolve())])
        with self.assertRaises(PermissionError):
            self.public.resolve_user_path(self.bob, str(restricted))
        with self.assertRaises(PermissionError):
            self.public.add_root(self.bob, str(restricted / 'child'))


if __name__ == '__main__':
    unittest.main()
