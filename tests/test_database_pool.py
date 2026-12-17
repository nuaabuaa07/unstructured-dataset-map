"""Connection reuse and cancellation polling regressions."""

import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from app.database import Database
from app.services import _cached_cancel_check


class DatabasePoolTests(unittest.TestCase):
    def test_disk_connection_is_reused_across_threads(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Database(Path(directory) / 'platform.sqlite3')
            with db.connect() as conn:
                original = id(conn)
                conn.execute("INSERT INTO users(username,password_hash) VALUES('pooled','hash')")
            with ThreadPoolExecutor(max_workers=1) as executor:
                def read_user():
                    with db.connect() as conn:
                        return id(conn), conn.execute(
                            "SELECT username FROM users WHERE username='pooled'").fetchone()[0]
                reused, username = executor.submit(read_user).result()
            self.assertEqual(reused, original)
            self.assertEqual(username, 'pooled')

    def test_failed_transaction_is_rolled_back_before_reuse(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Database(Path(directory) / 'platform.sqlite3')
            with self.assertRaises(RuntimeError):
                with db.connect() as conn:
                    conn.execute("INSERT INTO users(username,password_hash) VALUES('rolled-back','hash')")
                    raise RuntimeError('abort')
            self.assertIsNone(db.one("SELECT id FROM users WHERE username='rolled-back'"))

    def test_nested_database_call_does_not_wait_for_its_own_pool_slot(self):
        with tempfile.TemporaryDirectory() as directory, patch('app.database.SQLITE_IDLE_POOL_SIZE', 1):
            db = Database(Path(directory) / 'platform.sqlite3')
            with db.connect() as outer:
                with db.connect() as inner:
                    self.assertNotEqual(id(outer), id(inner))
                    self.assertEqual(inner.execute('SELECT 1').fetchone()[0], 1)

    def test_top_level_checkout_is_bounded(self):
        with tempfile.TemporaryDirectory() as directory, patch('app.database.SQLITE_IDLE_POOL_SIZE', 1):
            db = Database(Path(directory) / 'platform.sqlite3')
            entered_first = threading.Event()
            release_first = threading.Event()
            entered_second = threading.Event()

            def first():
                with db.connect():
                    entered_first.set()
                    release_first.wait(2)

            def second():
                with db.connect():
                    entered_second.set()

            with ThreadPoolExecutor(max_workers=2) as executor:
                first_future = executor.submit(first)
                self.assertTrue(entered_first.wait(1))
                second_future = executor.submit(second)
                self.assertFalse(entered_second.wait(0.05))
                release_first.set()
                first_future.result(timeout=2)
                second_future.result(timeout=2)
                self.assertTrue(entered_second.is_set())

    def test_cancellation_check_uses_bounded_database_polling(self):
        reads = []
        with patch('app.services.time.monotonic', side_effect=[10.0, 10.1, 10.6, 10.7]):
            check = _cached_cancel_check(lambda: reads.append(1) or len(reads) == 2)
            self.assertFalse(check())
            self.assertFalse(check())
            self.assertTrue(check())
            self.assertTrue(check())
        self.assertEqual(len(reads), 2)


if __name__ == '__main__':
    unittest.main()
