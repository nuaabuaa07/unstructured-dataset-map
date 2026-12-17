from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.config import Config
from app.database import Database
from app.scanner import scan_root
from app.services import PlatformService


class ScanLeafLevelTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.root = base / 'datasets'
        self.leaf = self.root / 'corpus' / 'a' / 'b' / 'c' / 'd' / 'e'
        self.leaf.mkdir(parents=True)
        for folder in list(self.leaf.parents)[:5] + [self.leaf]:
            if folder == self.root:
                continue
            (folder / 'part.jsonl').write_text('{"text":"sample"}\n')
        config = Config(base, base / 'db.sqlite3', base / 'users', '127.0.0.1',
                        8790, 300, 60, 65536, 65536, (str(self.root),), '', '', 30)
        self.service = PlatformService(Database(config.database), config)
        self.user_id = self.service.register('scan_leaf', 'strong-password-123')
        self.root_id = next(row['id'] for row in self.service.roots(self.user_id)
                            if row['path'] == str(self.root.resolve()))

    def scan(self):
        return scan_root(self.service.db, self.user_id, self.root_id, str(self.root), 60)

    def test_deep_branch_compresses_middle_and_l4_is_physical_leaf(self):
        self.scan()
        items = self.service.datasets(self.user_id)
        by_id = {item['id']: item for item in items}
        leaf = next(item for item in items if item['path'] == str(self.leaf.resolve()))
        self.assertEqual(leaf['level'], 4)
        self.assertEqual(len(items), 4)
        for item in items:
            if item['level'] == 1:
                self.assertEqual(Path(item['path']).parent, self.root.resolve())
            if item['parent_id']:
                self.assertEqual(item['level'], by_id[item['parent_id']]['level'] + 1)
            if item['level'] == 4:
                self.assertTrue(all(path.is_file() and path.suffix == '.jsonl'
                                    for path in Path(item['path']).iterdir()))

    def test_non_data_file_or_hidden_subfolder_disqualifies_l4(self):
        (self.leaf / 'README.md').write_text('notes')
        self.scan()
        self.assertFalse(any(item['level'] == 4 for item in self.service.datasets(self.user_id)))
        (self.leaf / 'README.md').unlink()
        (self.leaf / '.cache').mkdir()
        self.scan()
        self.assertFalse(any(item['level'] == 4 for item in self.service.datasets(self.user_id)))

    def test_skip_existing_repairs_old_levels(self):
        self.scan()
        with self.service.db.connect() as conn:
            conn.execute('UPDATE datasets SET level=4 WHERE user_id=?', (self.user_id,))
        self.scan()
        items = self.service.datasets(self.user_id)
        by_id = {item['id']: item for item in items}
        self.assertEqual(sorted(item['level'] for item in items), [1, 2, 3, 4])
        self.assertTrue(all(not item['parent_id'] or item['level'] ==
                            by_id[item['parent_id']]['level'] + 1 for item in items))

    def test_filtered_l1_does_not_promote_deeper_dataset(self):
        top = str((self.root / 'corpus').resolve())
        scan_root(self.service.db, self.user_id, self.root_id, str(self.root), 60,
                  candidate_filter=lambda _items: {top})
        self.assertFalse(self.service.datasets(self.user_id))

    def test_whitelist_cannot_exceed_300_descendants(self):
        l1 = self.root / 'corpus'
        for index in range(301):
            folder = l1 / f'forced-{index:03d}'
            folder.mkdir()
            (folder / 'part.jsonl').write_text('{"text":"sample"}\n')
            self.service.add_rule(self.user_id, str(folder), 'allow')
        with self.assertRaisesRegex(ValueError, '子集超过 300'):
            self.scan()
        self.assertFalse(self.service.datasets(self.user_id))

    def test_conflicting_whitelist_keeps_old_index(self):
        self.scan()
        original = [(item['path'], item['level']) for item in self.service.datasets(self.user_id)]
        for folder in [self.root / 'corpus' / 'a', self.root / 'corpus' / 'a' / 'b',
                       self.root / 'corpus' / 'a' / 'b' / 'c', self.leaf]:
            self.service.add_rule(self.user_id, str(folder), 'allow')
        with self.assertRaisesRegex(ValueError, '白名单数据集与 L1–L4'):
            self.scan()
        self.assertEqual([(item['path'], item['level']) for item in
                          self.service.datasets(self.user_id)], original)


if __name__ == '__main__':
    unittest.main()
