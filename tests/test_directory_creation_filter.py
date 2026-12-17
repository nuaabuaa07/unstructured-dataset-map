from __future__ import annotations

import tempfile
import struct
import unittest
from pathlib import Path
from unittest.mock import patch

from app.config import Config
from app.database import Database
from app.dataset_filters import creation_time_hit
from app.directory_times import directory_creation_time
from app.services import PlatformService


class DirectoryCreationFilterTests(unittest.TestCase):
    def test_linux_statx_reads_birthtime_only_when_reported(self):
        def statx(_dirfd, _path, _flags, _mask, buffer):
            struct.pack_into('=I', buffer, 0, 0x0801)
            struct.pack_into('=H', buffer, 28, 0o040755)
            struct.pack_into('=qI', buffer, 80, 1_700_000_000, 500_000_000)
            return 0

        with patch('app.directory_times.sys.platform', 'linux'), \
                patch('app.directory_times._linux_statx', return_value=statx):
            self.assertEqual(directory_creation_time('/datasets/one'), 1_700_000_000.5)

    def test_time_windows_and_unknown_creation_time(self):
        now = 1_800_000_000.0
        item = {'_directory_created_at': now - 8 * 86400}
        self.assertTrue(creation_time_hit(item, 'all', now))
        self.assertFalse(creation_time_hit(item, 'week', now))
        self.assertTrue(creation_time_hit(item, 'month', now))
        self.assertTrue(creation_time_hit(item, 'year', now))
        self.assertFalse(creation_time_hit({}, 'week', now))

    def test_birthtime_unavailable_is_not_replaced_by_ctime(self):
        with patch('app.directory_times.sys.platform', 'linux'), \
                patch('app.directory_times._linux_statx', return_value=None):
            self.assertIsNone(directory_creation_time('/datasets/one'))

    def test_birthtime_is_cached_per_dataset_and_is_user_scoped(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            root = base / 'datasets'
            dataset = root / 'one'
            dataset.mkdir(parents=True)
            config = Config(base, base / 'db.sqlite3', base / 'artifacts',
                            '127.0.0.1', 8790, 300, 60, 65536, 65536,
                            (str(root),), '', '', 30)
            service = PlatformService(Database(config.database), config)
            user = service.register('alice', 'strong-password-123')
            other = service.register('bob', 'strong-password-456')
            root_id = service.roots(user)[0]['id']
            with service.db.connect() as conn:
                dataset_id = conn.execute(
                    'INSERT INTO catalog_datasets(user_id,root_id,path,name) VALUES(?,?,?,?)',
                    (user, root_id, str(dataset.resolve()), 'one')).lastrowid
            with patch('app.services.directory_creation_time', return_value=1_700_000_000.0) as read:
                self.assertEqual(service.dataset_directory_creation_times(user),
                                 {dataset_id: 1_700_000_000.0})
                self.assertEqual(service.dataset_directory_creation_times(user),
                                 {dataset_id: 1_700_000_000.0})
                self.assertEqual(read.call_count, 1)
            self.assertEqual(service.dataset_directory_creation_times(other),
                             {dataset_id: 1_700_000_000.0})
