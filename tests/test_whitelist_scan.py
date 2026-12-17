from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.config import Config
from app.database import Database
from app.services import PlatformService


class WhitelistScanTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.root = base / 'datasets'
        self.target = self.root / 'corpus' / 'new_subset'
        self.other = self.root / 'other' / 'part.jsonl'
        self.target.mkdir(parents=True)
        self.other.parent.mkdir(parents=True)
        (self.target / 'part.jsonl').write_text('{"text":"target"}\n')
        self.other.write_text('{"text":"other"}\n')
        config = Config(base, base / 'db.sqlite3', base / 'users', '127.0.0.1',
                        8790, 300, 60, 65536, 65536, (str(self.root),), '', '', 30)
        self.service = PlatformService(Database(config.database), config)
        self.user = self.service.register('whitelist_user', 'strong-password-123')
        self.root_id = next(row['id'] for row in self.service.roots(self.user)
                            if row['path'] == str(self.root.resolve()))

    def test_whitelist_only_scans_target_and_keeps_other_records(self):
        self.service.scan(self.user)
        before = {item['path']: item for item in self.service.datasets(self.user)}
        newer = self.root / 'corpus' / 'newer'
        newer.mkdir()
        (newer / 'part.jsonl').write_text('{"text":"new"}\n')
        extra = self.root / 'other' / 'later.jsonl'
        extra.write_text('{"text":"later"}\n')
        self.service.add_rule(self.user, str(newer), 'allow')
        self.service.save_scan_options(self.user, False, None, whitelist_only=True)
        self.assertTrue(self.service.settings(self.user)['scan_whitelist_only'])
        result = self.service.scan(self.user, whitelist_only=True)
        self.assertEqual(len(result), 1)
        self.assertLess(result[0]['directories'], 5)
        after = {item['path']: item for item in self.service.datasets(self.user)}
        self.assertEqual(set(after) - set(before), {str(newer.resolve())})
        self.assertEqual(after[str(newer.resolve())]['level'], 2)
        self.assertEqual(after[str(self.other.parent.resolve())]['status'], 'active')
        self.assertEqual(after[str(self.other.parent.resolve())]['file_count'],
                         before[str(self.other.parent.resolve())]['file_count'])

    def test_whitelist_only_does_not_mark_unrelated_registration_missing(self):
        self.service.scan(self.user)
        self.service.add_rule(self.user, str(self.target), 'allow')
        self.other.unlink()
        self.service.scan(self.user, whitelist_only=True)
        self.assertEqual(self.service.dataset(self.user, next(item['id'] for item in
                         self.service.datasets(self.user) if item['path'] ==
                         str(self.other.parent.resolve())))['status'], 'active')

    def test_snapshot_list_preview_restore_are_user_scoped(self):
        self.service.add_rule(self.user, str(self.target), 'allow')
        snapshot_id = self.service.save_whitelist_snapshot(self.user, '第一批')
        self.assertEqual(self.service.whitelist_snapshots(self.user)[0]['path_count'], 1)
        self.assertEqual(self.service.whitelist_snapshot_detail(self.user, snapshot_id)['paths'],
                         [str(self.target.resolve())])
        second = self.service.register('another_user', 'different-password-123')
        self.assertEqual(self.service.whitelist_snapshots(second), [])
        with self.assertRaisesRegex(ValueError, '无权访问'):
            self.service.load_whitelist_snapshot(second, snapshot_id)
        self.service.add_rule(self.user, str(self.other.parent), 'allow')
        self.service.add_rule(self.user, str(self.other.parent), 'deny')
        self.service.set_root_enabled(self.user, self.root_id, False)
        with self.assertRaisesRegex(ValueError, '已启用根目录'):
            self.service.load_whitelist_snapshot(self.user, snapshot_id)
        self.service.set_root_enabled(self.user, self.root_id, True)
        restored = self.service.load_whitelist_snapshot(self.user, snapshot_id)
        self.assertEqual(restored['count'], 1)
        self.assertEqual([row['path'] for row in self.service.rules(self.user)
                          if row['kind'] == 'allow'],
                         [str(self.target.resolve())])
        self.assertEqual([row['path'] for row in self.service.rules(self.user)
                          if row['kind'] == 'deny'], [str(self.other.parent.resolve())])

    def test_old_whitelist_snapshot_table_adds_and_backfills_path_count(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'legacy.sqlite3'
            connection = sqlite3.connect(path)
            connection.execute('''CREATE TABLE whitelist_snapshots (
                id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL,
                name TEXT NOT NULL, paths_json TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )''')
            connection.execute(
                "INSERT INTO whitelist_snapshots(user_id,name,paths_json) VALUES(1,'legacy','[\"/a\",\"/b\"]')")
            connection.commit()
            connection.close()

            database = Database(path)
            row = database.one('SELECT path_count FROM whitelist_snapshots WHERE id=1')
            self.assertEqual(row['path_count'], 2)

    def test_whitelist_mode_does_not_enumerate_root_siblings(self):
        import os
        self.service.add_rule(self.user, str(self.target), 'allow')
        original = os.scandir
        visited = []

        def tracked(path):
            visited.append(str(path))
            return original(path)

        with patch('app.scanner.os.scandir', side_effect=tracked):
            self.service.scan(self.user, whitelist_only=True)
        self.assertNotIn(str(self.root.resolve()), visited)
        self.assertIn(str(self.target.resolve()), visited)
        items = {item['path']: item for item in self.service.datasets(self.user)}
        l1 = items[str((self.root / 'corpus').resolve())]
        target = items[str(self.target.resolve())]
        self.assertEqual((l1['level'], target['level']), (1, 2))
        self.assertEqual(target['parent_id'], l1['id'])

    def test_whitelist_only_requires_a_whitelist(self):
        with self.assertRaisesRegex(ValueError, '请先添加白名单路径'):
            self.service.scan(self.user, whitelist_only=True)

    def test_disabled_root_is_not_a_whitelist_scan_anchor(self):
        self.service.add_rule(self.user, str(self.target), 'allow')
        self.service.set_root_enabled(self.user, self.root_id, False)
        with self.assertRaisesRegex(PermissionError, '添加并启用对应根路径'):
            self.service.add_rule(self.user, str(self.other.parent), 'allow')
        with self.assertRaisesRegex(ValueError, '请添加并启用对应根路径'):
            self.service.scan(self.user, whitelist_only=True)
        with self.assertRaisesRegex(ValueError, '请添加并启用对应根路径'):
            self.service.scan(self.user)
        self.assertFalse(self.service.datasets(self.user))

    def test_new_whitelist_is_child_of_nearest_registered_ancestor(self):
        self.service.scan(self.user)
        child = self.target / 'mid' / 'deep' / 'new_leaf'
        child.mkdir(parents=True)
        (child / 'part.jsonl').write_text('{"text":"new"}\n')
        self.service.add_rule(self.user, str(child), 'allow')
        result = self.service.scan(self.user, whitelist_only=True)
        self.assertFalse(result[0].get('error'))
        items = {item['path']: item for item in self.service.datasets(self.user)}
        parent = items[str(self.target.resolve())]
        registered = items[str(child.resolve())]
        self.assertEqual(registered['parent_id'], parent['id'])
        self.assertEqual(registered['level'], parent['level'] + 1)
        self.assertNotIn(str((self.target / 'mid').resolve()), items)
        self.assertNotIn(str((self.target / 'mid' / 'deep').resolve()), items)

    def test_new_child_below_existing_l4_requires_full_scan(self):
        parent = self.root / 'deep' / 'a' / 'b' / 'leaf'
        parent.mkdir(parents=True)
        for folder in (self.root / 'deep', self.root / 'deep' / 'a',
                       self.root / 'deep' / 'a' / 'b', parent):
            (folder / 'part.jsonl').write_text('{"text":"old"}\n')
        self.service.scan(self.user)
        parent_record = next(item for item in self.service.datasets(self.user)
                             if item['path'] == str(parent.resolve()))
        self.assertEqual(parent_record['level'], 4)
        child = parent / 'new'
        child.mkdir()
        (child / 'part.jsonl').write_text('{"text":"new"}\n')
        self.service.add_rule(self.user, str(child), 'allow')
        result = self.service.scan(self.user, whitelist_only=True)
        self.assertIn('现有 L4 数据集下', result[0]['error'])
        self.assertFalse(any(item['path'] == str(child.resolve()) for item in
                             self.service.datasets(self.user)))


if __name__ == '__main__':
    unittest.main()
