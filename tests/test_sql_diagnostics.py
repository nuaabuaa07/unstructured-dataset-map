from __future__ import annotations

import sqlite3
import unittest
from unittest.mock import patch

from app import database


class SqlDiagnosticsTests(unittest.TestCase):
    def test_connection_records_queries_batches_and_redacts_values(self):
        observer = database._SqlDiagnostics()
        with patch.object(database, '_sql_diagnostics', observer):
            conn = sqlite3.connect(':memory:', factory=database._DiagnosticConnection)
            try:
                conn.execute('CREATE TABLE items (value TEXT)')
                conn.executemany('INSERT INTO items(value) VALUES (?)', [('secret',), ('other',)])
                self.assertEqual(conn.cursor().execute(
                    "SELECT value FROM items WHERE value='secret'").fetchone()[0], 'secret')
                conn.commit()
            finally:
                conn.close()
        self.assertTrue(any(entry[5] == 'executemany' for entry in observer.stats.values()))
        self.assertTrue(any(entry[5] == 'commit' for entry in observer.stats.values()))
        self.assertFalse(any('secret' in entry[4] for entry in observer.stats.values()))

    def test_repeated_slow_query_logs_once_per_window(self):
        observer = database._SqlDiagnostics()
        with patch.object(database.diagnostic_logger, 'warning') as warning:
            observer.record('SELECT * FROM items WHERE id=?', 'execute', 2)
            observer.record('SELECT * FROM items WHERE id=?', 'execute', 3)
        self.assertEqual(warning.call_count, 1)
        self.assertEqual(next(iter(observer.stats.values()))[0], 2)
