from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.database import Database
from app.config import Config
from app.services import PlatformService


class EndpointGroupSystemTypeTests(unittest.TestCase):
    def test_service_saves_and_changes_group_type(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            config = Config(base, base / 'platform.sqlite3', base / 'users',
                            '127.0.0.1', 8790, 300, 60, 65536, 65536,
                            (), '', '', 30)
            service = PlatformService(Database(config.database), config)
            user_id = service.register('system_user', 'strong-password-123')
            group_id = service.save_endpoint_group(user_id, 'decision', 'model', '',
                                                   ['http://localhost:8000'],
                                                   system_type='system1')
            self.assertEqual(service.endpoint_groups(user_id)[0]['system_type'], 'system1')
            service.save_endpoint_group(user_id, 'decision', 'model', '',
                                        ['http://localhost:8000'], group_id,
                                        system_type='system2')
            self.assertEqual(service.endpoint_groups(user_id)[0]['system_type'], 'system2')

    def test_existing_groups_migrate_to_system2(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'platform.sqlite3'
            with sqlite3.connect(path) as conn:
                conn.execute('''CREATE TABLE endpoint_groups (
                    id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL,
                    name TEXT NOT NULL, model TEXT NOT NULL,
                    api_key TEXT NOT NULL DEFAULT '',
                    endpoints_json TEXT NOT NULL DEFAULT '[]',
                    next_index INTEGER NOT NULL DEFAULT 0,
                    disable_thinking INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(user_id,name))''')
                conn.execute("INSERT INTO endpoint_groups(user_id,name,model) VALUES(1,'old','chat')")
            database = Database(path)
            row = database.one('SELECT system_type FROM endpoint_groups WHERE name=?', ('old',))
            self.assertEqual(row['system_type'], 'system2')
