from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.config import Config
from app.database import Database
from app.services import PlatformService


class DisabledRootExplorationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.first = base / 'first'
        self.second = base / 'second'
        for root in (self.first, self.second):
            folder = root / 'corpus'
            folder.mkdir(parents=True)
            (folder / 'part.jsonl').write_text('{"text":"sample"}\n', encoding='utf-8')
        config = Config(base, base / 'db.sqlite3', base / 'users', '127.0.0.1',
                        8790, 300, 60, 65536, 65536,
                        (str(self.first), str(self.second)), '', '', 30)
        self.service = PlatformService(Database(config.database), config)
        self.user = self.service.register('root_browser', 'strong-password-123')

    def test_disabled_root_remains_browsable_but_is_not_scanned(self):
        self.service.scan(self.user)
        first_root = next(root for root in self.service.roots(self.user)
                          if root['path'] == str(self.first.resolve()))
        self.service.set_root_enabled(self.user, first_root['id'], False)

        self.assertEqual(len(self.service.roots(self.user)), 2)
        self.assertIn(first_root['id'], {item['root_id'] for item in
                                       self.service.datasets_for_exploration(self.user)})
        self.assertEqual(self.service.resolve_user_path(self.user, str(self.first)),
                         self.first.resolve())
        self.assertTrue(any(item['name'] == 'corpus' for item in
                            self.service.raw_children(self.user, str(self.first))))
        self.assertIn(str((self.first / 'corpus').resolve()),
                      self.service.search_raw_tree(self.user, str(self.first), 'corpus')['paths'])

        results = self.service.scan(self.user)
        self.assertEqual([result['root'] for result in results], [str(self.second.resolve())])


if __name__ == '__main__':
    unittest.main()
