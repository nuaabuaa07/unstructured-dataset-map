from __future__ import annotations

import sqlite3
import select
import socket
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

from app.config import Config
from app.database import Database
from app.services import PlatformService


class MemoryDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'platform.sqlite3'

    def test_restores_existing_disk_database_then_uses_atomic_snapshots(self):
        legacy = Database(self.path)
        with legacy.connect() as conn:
            conn.execute("INSERT INTO users(username,password_hash) VALUES('before','hash')")
        original_bytes = self.path.read_bytes()

        memory = Database(self.path, in_memory=True)
        with memory.connect() as conn:
            conn.execute("INSERT INTO users(username,password_hash) VALUES('after','hash')")
        self.assertEqual(self.path.read_bytes(), original_bytes)
        self.assertFalse(memory.snapshot_path.exists())

        memory.snapshot()
        self.assertEqual(self.path.read_bytes(), original_bytes)
        with sqlite3.connect(memory.snapshot_path) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM users').fetchone()[0], 2)
        memory.snapshot(final=True)
        with self.assertRaises(RuntimeError):
            memory.one('SELECT 1')

        restored = Database(self.path, in_memory=True)
        self.assertEqual(restored.one('SELECT COUNT(*) AS n FROM users')['n'], 2)
        restored.snapshot(final=True)

    def test_failed_snapshot_keeps_previous_image_and_final_can_retry(self):
        memory = Database(self.path, in_memory=True)
        memory.snapshot()
        with memory.connect() as conn:
            conn.execute("INSERT INTO users(username,password_hash) VALUES('new','hash')")
        with patch('app.database.os.replace', side_effect=OSError('simulated NFS outage')):
            with self.assertRaises(OSError):
                memory.snapshot(final=True)
        with sqlite3.connect(memory.snapshot_path) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM users').fetchone()[0], 0)
        with self.assertRaises(RuntimeError):
            memory.one('SELECT 1')
        memory.snapshot(final=True)
        with sqlite3.connect(memory.snapshot_path) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM users').fetchone()[0], 1)

    def test_named_memory_connections_share_committed_state(self):
        memory = Database(self.path, in_memory=True)
        with memory.connect() as conn:
            conn.execute("INSERT INTO users(username,password_hash) VALUES('shared','hash')")
        self.assertEqual(memory.one("SELECT username FROM users WHERE username='shared'")['username'], 'shared')
        with self.assertRaisesRegex(RuntimeError, '已有服务实例'):
            Database(self.path, in_memory=True)
        memory.snapshot(final=True)

    def test_platform_service_state_survives_restart(self):
        base = Path(self.temp.name)
        root = base / 'datasets'
        (root / 'sample').mkdir(parents=True)
        (root / 'sample' / 'part.jsonl').write_text('{"text":"example"}\n', encoding='utf-8')
        config = Config(base, self.path, base / 'users', '127.0.0.1', 8790,
                        300, 60, 65536, 65536, (str(root),), '', '', 30)
        memory = Database(self.path, in_memory=True)
        service = PlatformService(memory, config)
        user_id = service.register('memory_user', 'password-123456')
        service.scan(user_id)
        self.assertTrue(service.datasets(user_id))
        memory.snapshot(final=True)

        restored = Database(self.path, in_memory=True)
        restored_service = PlatformService(restored, config)
        self.assertEqual(restored_service.login('memory_user', 'password-123456'), user_id)
        self.assertTrue(restored_service.datasets(user_id))
        restored.snapshot(final=True)

    def test_corrupt_latest_snapshot_does_not_silently_load_stale_database(self):
        legacy = Database(self.path)
        with legacy.connect() as conn:
            conn.execute("INSERT INTO users(username,password_hash) VALUES('old','hash')")
        snapshot_path = self.path.with_name(self.path.name + '.snapshot')
        snapshot_path.write_bytes(b'not a SQLite database')
        with self.assertRaises(sqlite3.DatabaseError):
            Database(self.path, in_memory=True)

    def test_sigterm_runs_application_final_snapshot_hook(self):
        config_path = Path(self.temp.name) / 'config.yaml'
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            port = listener.getsockname()[1]
        config_path.write_text(textwrap.dedent(f'''\
            server:
              host: 127.0.0.1
              port: {port}
            storage:
              database: data/platform.sqlite3
              artifacts: data/users
              mode: memory
              snapshot_interval_seconds: 3600
            dataset_roots: []
        '''), encoding='utf-8')
        script = textwrap.dedent('''\
            import sys
            from pathlib import Path
            import app.config as config_module
            config_module.PROJECT_DIR = Path(sys.argv[1]).resolve()
            import main
            from nicegui import app
            service_ref = []
            original_service = main.PlatformService
            class CapturedService(original_service):
                def __init__(self, db, config):
                    super().__init__(db, config)
                    service_ref.append(self)
            main.PlatformService = CapturedService
            def after_start():
                service_ref[0].register('sigterm_user', 'password-123456')
                print('READY', flush=True)
            app.on_startup(after_start)
            sys.argv = ['main.py', '--config', sys.argv[2]]
            main.launch()
        ''')
        process = subprocess.Popen(
            [sys.executable, '-c', script, self.temp.name, str(config_path)],
            cwd=Path(__file__).resolve().parents[1],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            ready, _, _ = select.select([process.stdout], [], [], 10)
            self.assertTrue(ready, 'NiceGUI 启动超时')
            first_line = process.stdout.readline().strip()
            while (first_line.startswith('NiceGUI ready to go')
                   or '[atlas-debug]' in first_line):
                first_line = process.stdout.readline().strip()
            if first_line != 'READY' and process.poll() is not None:
                self.fail(f'NiceGUI 提前退出：{process.stderr.read()[-2000:]}')
            self.assertEqual(first_line, 'READY')
            process.terminate()  # SIGTERM, equivalent to `kill <PID>`.
            process.wait(timeout=15)
            self.assertIn('内存数据库最终快照完成',
                          process.stdout.read() + process.stderr.read())
            snapshot = Path(self.temp.name) / 'data' / 'platform.sqlite3.snapshot'
            with sqlite3.connect(snapshot) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM users WHERE username='sigterm_user'").fetchone()[0], 1)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            process.stdout.close()
            process.stderr.close()


if __name__ == '__main__':
    unittest.main()
