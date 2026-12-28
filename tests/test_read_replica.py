from __future__ import annotations

import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from app.read_replica import ReadReplica


class ReadReplicaTests(unittest.TestCase):
    def test_copy_is_read_only_and_stale_copy_falls_back(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'working.sqlite3'
            with sqlite3.connect(path) as conn:
                conn.execute('CREATE TABLE items(value INTEGER)')
                conn.execute('INSERT INTO items VALUES (1)')
            replica = ReadReplica(path, 10)
            try:
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    with replica.connection() as cached:
                        if cached is not None:
                            self.assertEqual(cached.execute('SELECT value FROM items').fetchone()[0], 1)
                            with self.assertRaises(sqlite3.OperationalError):
                                cached.execute('INSERT INTO items VALUES (2)')
                            break
                    time.sleep(0.01)
                else:
                    self.fail('内存副本未就绪')
                with sqlite3.connect(path) as conn:
                    conn.execute('INSERT INTO items VALUES (2)')
                with replica.connection() as cached:
                    self.assertIsNone(cached)
            finally:
                replica.close()
