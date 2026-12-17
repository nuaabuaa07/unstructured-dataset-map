from __future__ import annotations

import tempfile
import asyncio
import unittest
from pathlib import Path

from app.database import Database
from app.config import Config
from app.manual_datasets import preview_leaf_dataset_level, register_leaf_dataset
from app.registration_workflows import (control_workflow, run_workflow,
                                        submit_workflow, workflow_rows)
from app.services import PlatformService


class _Service:
    def __init__(self, db):
        self.db = db

    def _require_catalog_write(self, allowed):
        if not allowed:
            raise PermissionError('not allowed')

    def resolve_user_path(self, user_id, path):
        return Path(path).resolve()

    def roots(self, user_id):
        return [dict(row) for row in self.db.all('SELECT * FROM roots WHERE user_id=?',
                                                (user_id,))]


class RegistrationWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.leaf = self.root / 'leaf'
        self.leaf.mkdir()
        (self.leaf / 'data.jsonl').write_text('{}\n', encoding='utf-8')
        self.service = _Service(Database(self.root / 'test.sqlite3'))
        with self.service.db.connect() as conn:
            conn.execute("INSERT INTO users(id,username,password_hash) VALUES(1,'alice','x')")
            conn.execute("INSERT INTO users(id,username,password_hash) VALUES(2,'bob','x')")
            conn.execute('INSERT INTO roots(user_id,path) VALUES(?,?)', (1, str(self.root)))
            conn.execute('INSERT INTO roots(user_id,path) VALUES(?,?)', (2, str(self.root)))
            conn.execute('INSERT INTO user_root_permissions(user_id,path) VALUES(?,?)',
                         (1, str(self.root)))
            conn.execute('INSERT INTO user_root_permissions(user_id,path) VALUES(?,?)',
                         (2, str(self.root)))

    def test_submit_orders_stages_and_prevents_same_user_duplicate(self):
        workflow_id = submit_workflow(self.service, 1, str(self.leaf),
                                      ['quality', 'scan'],
                                      {'catalog': {'root_path': str(self.root)}},
                                      management_access=True)
        row = workflow_rows(self.service, 1)[0]
        self.assertEqual(row['id'], workflow_id)
        self.assertEqual(row['stages_json'], '["scan", "quality"]')
        with self.assertRaisesRegex(ValueError, '已有未结束'):
            submit_workflow(self.service, 1, str(self.leaf), ['scan'],
                            {'catalog': {'root_path': str(self.root)}},
                            management_access=True)
        self.assertIsInstance(submit_workflow(self.service, 2, str(self.leaf),
                                              ['scan'], {'catalog': {'root_path': str(self.root)}},
                                              management_access=True), int)

    def test_instance_control_and_ownership(self):
        workflow_id = submit_workflow(self.service, 1, str(self.leaf),
                                      ['scan'], {'catalog': {'root_path': str(self.root)}},
                                      management_access=True)
        self.assertTrue(control_workflow(self.service, 1, workflow_id, 'pause'))
        self.assertEqual(workflow_rows(self.service, 1)[0]['status'], 'paused')
        self.assertTrue(control_workflow(self.service, 1, workflow_id, 'resume'))
        self.assertTrue(control_workflow(self.service, 1, workflow_id, 'terminate'))
        self.assertEqual(workflow_rows(self.service, 1)[0]['status'], 'terminated')
        with self.assertRaisesRegex(ValueError, '不存在'):
            control_workflow(self.service, 2, workflow_id, 'pause')

    def test_pause_does_not_touch_independent_jobs(self):
        workflow_id = submit_workflow(self.service, 1, str(self.leaf),
                                      ['metadata'], {}, management_access=True)
        with self.service.db.connect() as conn:
            root_id = conn.execute('SELECT id FROM roots WHERE user_id=? AND path=?',
                                   (1, str(self.root))).fetchone()['id']
            dataset_id = conn.execute('''INSERT INTO catalog_datasets(user_id,root_id,path,name)
                VALUES(?,?,?,?)''', (1, root_id, str(self.leaf), 'leaf')).lastrowid
            conn.execute('''INSERT INTO metadata_jobs(user_id,dataset_id,workflow_id)
                VALUES(?,?,?)''', (1, dataset_id, workflow_id))
            conn.execute('''INSERT INTO metadata_jobs(user_id,dataset_id)
                VALUES(?,?)''', (1, dataset_id))
        control_workflow(self.service, 1, workflow_id, 'pause')
        rows = self.service.db.all('SELECT status,workflow_id FROM metadata_jobs ORDER BY id')
        self.assertEqual([(row['status'], row['workflow_id']) for row in rows],
                         [('paused', workflow_id), ('pending', None)])

    def test_registers_exact_leaf_and_preserves_source_file(self):
        root = self.root / 'datasets'
        leaf = root / 'nested' / 'leaf'
        leaf.mkdir(parents=True)
        source = leaf / 'data.jsonl'
        source.write_text('{"text":"sample"}\n', encoding='utf-8')
        (leaf / 'README.md').write_text('Sample dataset', encoding='utf-8')
        config = Config(self.root, self.root / 'platform.sqlite3', self.root / 'users',
                        '127.0.0.1', 8790, 300, 60, 65536, 65536,
                        (str(root),), '', '', 30)
        service = PlatformService(Database(config.database), config)
        user_id = service.register('sample_user', 'strong-password-123')
        original = source.read_bytes()
        dataset_id = register_leaf_dataset(service, user_id, str(leaf),
                                           selected_root=str(leaf.parent),
                                           confirm_new_root=True,
                                           management_access=True)
        item = service.dataset(user_id, dataset_id)
        self.assertEqual(item['path'], str(leaf.resolve()))
        self.assertEqual(item['level'], 1)
        self.assertEqual(item['data_file_count'], 1)
        self.assertEqual([row['id'] for row in service.quality_eligible_datasets(user_id)],
                         [dataset_id])
        self.assertEqual(source.read_bytes(), original)

    def test_scan_only_workflow_completes(self):
        root = self.root / 'datasets'
        root.mkdir()
        leaf = root / 'leaf'
        leaf.mkdir()
        (leaf / 'data.jsonl').write_text('{}\n', encoding='utf-8')
        config = Config(self.root, self.root / 'workflow.sqlite3', self.root / 'users',
                        '127.0.0.1', 8790, 300, 60, 65536, 65536,
                        (str(root),), '', '', 30)
        service = PlatformService(Database(config.database), config)
        user_id = service.register('workflow_user', 'strong-password-123')
        workflow_id = submit_workflow(service, user_id, str(leaf), ['scan'],
                                      {'catalog': {'root_path': str(root.resolve())}},
                                      management_access=True)
        asyncio.run(run_workflow(service, workflow_id))
        item = workflow_rows(service, user_id)[0]
        self.assertEqual(item['status'], 'done')
        self.assertEqual(item['stage_index'], 1)
        self.assertEqual(service.datasets(user_id)[0]['path'], str(leaf.resolve()))

    def test_missing_registration_skips_stage_and_continues(self):
        workflow_id = submit_workflow(self.service, 1, str(self.leaf),
                                      ['metadata', 'content'], {}, management_access=True)
        asyncio.run(run_workflow(self.service, workflow_id))
        row = workflow_rows(self.service, 1)[0]
        self.assertEqual(row['status'], 'done')
        self.assertEqual(row['stage_index'], 2)
        self.assertIn('metadata', row['stage_summary_json'])
        self.assertIn('content', row['stage_summary_json'])

    def test_workflow_metadata_queue_is_independent_of_manual_queue(self):
        root = self.root / 'datasets'
        root.mkdir()
        first = root / 'first'
        second = root / 'second'
        for leaf in (first, second):
            leaf.mkdir()
            (leaf / 'data.jsonl').write_text('{}\n', encoding='utf-8')
        config = Config(self.root, self.root / 'metadata.sqlite3', self.root / 'users',
                        '127.0.0.1', 8790, 300, 60, 65536, 65536,
                        (str(root),), '', '', 30)
        service = PlatformService(Database(config.database), config)
        user_id = service.register('metadata_user', 'strong-password-123')
        first_id = register_leaf_dataset(service, user_id, str(first), management_access=True)
        second_id = register_leaf_dataset(service, user_id, str(second), management_access=True)
        group_id = service.save_endpoint_group(user_id, 'test', 'model', '',
                                               ['http://127.0.0.1:8000'])
        workflow_id = submit_workflow(service, user_id, str(first), ['metadata'],
                                      {}, management_access=True)
        self.assertEqual(service.enqueue_metadata(
            user_id, [first_id], group_id=group_id, workflow_id=workflow_id,
            management_access=True), 1)
        self.assertEqual(service.enqueue_metadata(
            user_id, [second_id], group_id=group_id, management_access=True), 1)
        jobs = service.db.all('SELECT workflow_id FROM metadata_jobs ORDER BY id')
        self.assertEqual([job['workflow_id'] for job in jobs], [workflow_id, None])

    def test_preview_inherits_registered_parent_level(self):
        parent = self.root / 'parent'
        leaf = parent / 'stage' / 'leaf'
        leaf.mkdir(parents=True)
        (leaf / 'data.jsonl').write_text('{}\n', encoding='utf-8')
        root_id = self.service.roots(1)[0]['id']
        with self.service.db.connect() as conn:
            parent_id = conn.execute('''INSERT INTO catalog_datasets
                (user_id,root_id,path,name,level) VALUES(?,?,?,?,?)''',
                (1, root_id, str(parent), 'parent', 2)).lastrowid
        plan = preview_leaf_dataset_level(self.service, 1, str(leaf), str(self.root))
        self.assertEqual((plan['parent_id'], plan['level']), (parent_id, 3))

    def test_missing_parent_requires_explicit_new_root_confirmation(self):
        leaf = self.root / 'unregistered' / 'leaf'
        leaf.mkdir(parents=True)
        (leaf / 'data.jsonl').write_text('{}\n', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, '缺少已注册父级'):
            preview_leaf_dataset_level(self.service, 1, str(leaf), str(self.root))
        with self.assertRaisesRegex(ValueError, '明确确认'):
            preview_leaf_dataset_level(self.service, 1, str(leaf), str(leaf.parent))
        plan = preview_leaf_dataset_level(self.service, 1, str(leaf), str(leaf.parent),
                                          confirm_new_root=True)
        self.assertEqual(plan['level'], 1)
        self.assertTrue(plan['new_root'])
