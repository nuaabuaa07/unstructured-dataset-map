from __future__ import annotations

import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app.config import load_config
from app.database import Database, SQLITE_BUSY_TIMEOUT_SECONDS


class LocalSnapshotDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.project = tempfile.TemporaryDirectory()
        self.local = tempfile.TemporaryDirectory()
        self.addCleanup(self.project.cleanup)
        self.addCleanup(self.local.cleanup)
        self.legacy = Path(self.project.name) / 'platform.sqlite3'
        self.snapshot = Path(self.project.name) / 'platform.sqlite3.snapshot'
        self.live = Path(self.local.name) / 'platform.sqlite3'

    def database(self):
        return Database(self.legacy, local_path=self.live, snapshot_path=self.snapshot)

    def test_live_connection_waits_up_to_sixty_seconds_for_sqlite_lock(self):
        db = self.database()
        with db.connect() as conn:
            self.assertEqual(conn.execute('PRAGMA busy_timeout').fetchone()[0], 60000)
        self.assertEqual(SQLITE_BUSY_TIMEOUT_SECONDS, 60)
        db.snapshot(final=True)

    def test_snapshot_restores_local_writes_and_restart(self):
        legacy = Database(self.legacy)
        with legacy.connect() as conn:
            conn.execute("INSERT INTO users(username,password_hash) VALUES('old','hash')")
        with sqlite3.connect(self.legacy) as source, sqlite3.connect(self.snapshot) as target:
            source.backup(target)
        db = self.database()
        self.assertEqual(db.one('SELECT COUNT(*) AS n FROM users')['n'], 1)
        with db.connect() as conn:
            conn.execute("INSERT INTO users(username,password_hash) VALUES('new','hash')")
        self.assertTrue(self.snapshot.exists())
        with sqlite3.connect(self.snapshot) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM users').fetchone()[0], 1)
        db.snapshot(final=True)
        with sqlite3.connect(self.snapshot) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM users').fetchone()[0], 2)
        restarted = self.database()
        self.assertEqual(restarted.one('SELECT COUNT(*) AS n FROM users')['n'], 2)
        backups = list((self.live.parent / '.platform.sqlite3.backups').glob('*/platform.sqlite3'))
        self.assertEqual(len(backups), 1)
        restarted.snapshot(final=True)

    def test_failed_final_snapshot_keeps_old_image_and_can_retry(self):
        db = self.database()
        db.snapshot()
        with db.connect() as conn:
            conn.execute("INSERT INTO users(username,password_hash) VALUES('new','hash')")
        with patch('app.database.os.replace', side_effect=OSError('NFS unavailable')):
            with self.assertRaises(OSError):
                db.snapshot(final=True)
        with sqlite3.connect(self.snapshot) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM users').fetchone()[0], 0)
        self.assertEqual(list(db._snapshot_work_dir.iterdir()), [])
        with self.assertRaises(RuntimeError):
            db.one('SELECT 1')
        db.snapshot(final=True)
        with sqlite3.connect(self.snapshot) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM users').fetchone()[0], 1)

    def test_repeated_snapshots_leave_no_remote_temporary_sidecars(self):
        db = self.database()
        for _ in range(3):
            db.snapshot()
        self.assertEqual(list(self.snapshot.parent.glob('.platform.sqlite3.snapshot.*.tmp*')), [])
        self.assertEqual(list(db._snapshot_work_dir.iterdir()), [])
        with sqlite3.connect(self.snapshot) as conn:
            self.assertEqual(conn.execute('PRAGMA journal_mode').fetchone()[0], 'delete')
        db.snapshot(final=True)

    def test_startup_hides_and_bounds_old_temporary_files(self):
        orphan = self.snapshot.parent / (
            '.platform.sqlite3.snapshot.976.0fa90d2f2ea54cfc8563f150ce309cf2.tmp-shm')
        orphan.write_bytes(b'old leaked SQLite sidecar')
        unrelated = self.snapshot.parent / '.platform.sqlite3.snapshot.notes.tmp-shm'
        unrelated.write_bytes(b'keep')
        older_base = self.snapshot.parent / (
            '.platform.sqlite3.snapshot.976.aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.tmp')
        older_base.write_bytes(b'older partial snapshot')
        os.utime(older_base, ns=(1, 1))
        retained_base = self.snapshot.parent / (
            '.platform.sqlite3.snapshot.976.16f849d1452345ccbad5ae795970d26b.tmp')
        retained_sidecar = Path(str(retained_base) + '-wal')
        retained_base.write_bytes(b'possibly recoverable')
        retained_sidecar.write_bytes(b'keep')
        db = self.database()
        self.assertFalse(orphan.exists())
        self.assertTrue(unrelated.exists())
        self.assertFalse(older_base.exists())
        self.assertFalse(retained_base.exists())
        self.assertFalse(retained_sidecar.exists())
        self.assertEqual(sorted(item.name for item in db._snapshot_work_dir.iterdir()),
                         sorted((retained_base.name, retained_sidecar.name)))
        db.snapshot(final=True)

    def test_corrupt_snapshot_does_not_fall_back_to_legacy(self):
        Database(self.legacy)
        self.snapshot.write_bytes(b'broken')
        with self.assertRaises(sqlite3.DatabaseError):
            self.database()

    def test_missing_snapshot_archives_local_database_and_starts_fresh(self):
        self.live.write_bytes(b'local data requiring recovery')
        Path(str(self.live) + '-wal').write_bytes(b'old wal')
        Path(str(self.live) + '-shm').write_bytes(b'old shm')
        db = self.database()
        self.assertEqual(db.one('SELECT COUNT(*) AS n FROM users')['n'], 0)
        backup_dir = next((self.live.parent / '.platform.sqlite3.backups').iterdir())
        self.assertEqual((backup_dir / 'platform.sqlite3').read_bytes(), b'local data requiring recovery')
        self.assertEqual((backup_dir / 'platform.sqlite3-wal').read_bytes(), b'old wal')
        self.assertEqual((backup_dir / 'platform.sqlite3-shm').read_bytes(), b'old shm')
        db.snapshot(final=True)

    def test_missing_snapshot_ignores_legacy_project_database(self):
        legacy = Database(self.legacy)
        with legacy.connect() as conn:
            conn.execute("INSERT INTO users(username,password_hash) VALUES('old','hash')")
        db = self.database()
        self.assertEqual(db.one('SELECT COUNT(*) AS n FROM users')['n'], 0)
        db.snapshot(final=True)

    def test_second_instance_is_rejected(self):
        db = self.database()
        with self.assertRaisesRegex(RuntimeError, '已有服务实例'):
            self.database()
        db.snapshot(final=True)

    def test_final_snapshot_waits_for_active_transaction(self):
        db = self.database()
        entered = threading.Event()
        release = threading.Event()

        def writer():
            with db.connect() as conn:
                conn.execute("INSERT INTO users(username,password_hash) VALUES('late','hash')")
                entered.set()
                release.wait(5)

        thread = threading.Thread(target=writer)
        thread.start()
        self.assertTrue(entered.wait(5))
        finished = threading.Event()

        def close():
            db.snapshot(final=True)
            finished.set()

        closer = threading.Thread(target=close)
        closer.start()
        time.sleep(0.05)
        self.assertFalse(finished.is_set())
        release.set()
        thread.join(5)
        closer.join(5)
        self.assertTrue(finished.is_set())
        with sqlite3.connect(self.snapshot) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM users WHERE username='late'").fetchone()[0], 1)

    def test_yaml_paths_are_explicit_and_snapshot_stays_in_project(self):
        config_file = Path(self.project.name) / 'config.yaml'
        config_file.write_text(f'''storage:
  mode: local_snapshot
  database: data/legacy.sqlite3
  snapshot: data/saved.sqlite3
  local_database: {self.live}
dataset_roots: []
''', encoding='utf-8')
        project_dir = Path(self.project.name).resolve()
        with patch('app.config.PROJECT_DIR', project_dir):
            config = load_config(config_file)
        self.assertEqual(config.local_database, self.live.resolve())
        self.assertEqual(config.snapshot_database, project_dir / 'data' / 'saved.sqlite3')
        config_file.write_text(config_file.read_text().replace('data/saved.sqlite3', str(self.live)),
                               encoding='utf-8')
        with patch('app.config.PROJECT_DIR', project_dir):
            with self.assertRaisesRegex(ValueError, '项目目录内'):
                load_config(config_file)


if __name__ == '__main__':
    unittest.main()
