from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from app.config import Config
from app.database import Database
from app.services import PlatformService


class UnregisterBlacklistTests(unittest.TestCase):
    def setUp(self):
        project = tempfile.TemporaryDirectory()
        self.addCleanup(project.cleanup)
        base = Path(project.name)
        self.root = (base / 'datasets').resolve()
        self.parent = self.root / 'parent'
        self.child = self.parent / 'child'
        self.other = self.root / 'other'
        self.child.mkdir(parents=True)
        self.other.mkdir()
        (self.child / 'sample.jsonl').write_text('{"text":"keep"}\n', encoding='utf-8')
        config = Config(base, base / 'db.sqlite3', base / 'users', '127.0.0.1', 8790,
                        300, 60, 65536, 65536, (str(self.root),), '', '', 30)
        self.service = PlatformService(Database(config.database), config)
        self.user_id = self.service.register('owner', 'strong-password-123')
        self.other_user = self.service.register('other', 'strong-password-123')
        root_id = self.service.roots(self.user_id)[0]['id']
        with self.service.db.connect() as conn:
            self.parent_id = conn.execute(
                'INSERT INTO catalog_datasets(user_id,root_id,path,name) VALUES(?,?,?,?)',
                (self.user_id, root_id, str(self.parent.resolve()), 'parent')).lastrowid
            self.child_id = conn.execute(
                'INSERT INTO catalog_datasets(user_id,root_id,path,name,parent_id,level) VALUES(?,?,?,?,?,2)',
                (self.user_id, root_id, str(self.child.resolve()), 'child', self.parent_id)).lastrowid
            self.other_id = conn.execute(
                'INSERT INTO catalog_datasets(user_id,root_id,path,name) VALUES(?,?,?,?)',
                (self.user_id, root_id, str(self.other.resolve()), 'other')).lastrowid

    def test_unregister_parent_blocks_subtree_and_preserves_disk(self):
        report = self.service.unregister_and_blacklist(self.user_id, [self.parent_id])
        self.assertEqual(report, {'selected': 1, 'unregistered': 2})
        self.assertEqual([row['id'] for row in self.service.datasets(self.user_id)], [self.other_id])
        self.assertEqual([(row['path'], row['kind']) for row in self.service.rules(self.user_id)],
                         [(str(self.parent), 'deny')])
        self.assertEqual((self.child / 'sample.jsonl').read_text(encoding='utf-8'),
                         '{"text":"keep"}\n')
        self.service.add_root(self.user_id, str(self.child))
        self.service.scan(self.user_id)
        self.assertFalse(any(row['path'] in {str(self.parent), str(self.child)}
                             for row in self.service.datasets(self.user_id)))

    def test_admin_delete_subtree_cleans_results_assets_and_keeps_files(self):
        admin_service = PlatformService(
            self.service.db, replace(self.service.config, management_password='ops-secret'))
        asset_dir = admin_service.config.artifacts / str(self.user_id) / 'quality' / 'propella' / f'dataset-{self.child_id}'
        asset_dir.mkdir(parents=True)
        asset = asset_dir / 'annotations.jsonl.zst'
        asset.write_bytes(b'annotations')
        with admin_service.db.connect() as conn:
            conn.execute('''INSERT INTO catalog_metadata_snapshots
                (user_id,dataset_id,description,tags_json,metadata_source)
                VALUES(?,?,?,'{}','llm')''', (self.user_id, self.child_id, 'metadata'))
            conn.execute('''INSERT INTO catalog_quality_results
                (user_id,dataset_id,recognizer,endpoint_group_id,model_name,result_kind,asset_path)
                VALUES(?,?,'propella',1,'model','direct',?)''',
                         (self.user_id, self.child_id, str(asset)))
            job_id = conn.execute('''INSERT INTO content_jobs
                (user_id,dataset_id,endpoint_group_id,sampling_method,sample_limit,status)
                VALUES(?,?,1,'file_prefix',10,'done')''',
                                  (self.user_id, self.child_id)).lastrowid
            result_id = conn.execute('''INSERT INTO catalog_content_results
                (user_id,dataset_id,job_id,sampling_method,sample_limit,sample_size,
                 scanned_records,file_count,field_count,dataset_updated_at)
                VALUES(?,?,?,'file_prefix',10,1,1,1,1,'2026-01-01')''',
                                     (self.user_id, self.child_id, job_id)).lastrowid
            conn.execute('''INSERT INTO catalog_content_dimensions
                (result_id,user_id,field_path,display_name,role,value_type,chart_type,
                 transform,coverage,distinct_count)
                VALUES(?,?,'text','text','dimension','text','bar','none',1,1)''',
                         (result_id, self.user_id))
            group_id = conn.execute('INSERT INTO groups(user_id,name) VALUES(?,?)',
                                    (self.user_id, 'selected')).lastrowid
            conn.execute('''INSERT INTO group_items(user_id,group_id,path,item_kind)
                VALUES(?,?,?,'dataset')''', (self.user_id, group_id, str(self.child)))
        with self.assertRaises(PermissionError):
            admin_service.delete_registered_subtree(self.user_id, self.parent_id)
        admin_service.set_managed_root_permissions(
            self.user_id, 1, self.other_user, [], management_access=True)
        with self.assertRaises(ValueError):
            admin_service.delete_registered_subtree(self.other_user, self.parent_id,
                                                    management_access=True)
        self.assertTrue(asset.exists())
        report = admin_service.delete_registered_subtree(self.user_id, self.parent_id,
                                                         management_access=True)
        self.assertEqual(report['unregistered'], 2)
        self.assertEqual([row['id'] for row in admin_service.datasets(self.user_id)], [self.other_id])
        for table in ('metadata_snapshots', 'quality_results', 'content_jobs',
                      'content_results', 'content_dimensions', 'group_items'):
            self.assertEqual(admin_service.db.one(f'SELECT COUNT(*) AS n FROM {table}')['n'], 0)
        self.assertFalse(asset_dir.exists())
        self.assertTrue((self.child / 'sample.jsonl').exists())
        self.assertEqual([(row['path'], row['kind']) for row in admin_service.rules(self.user_id)],
                         [(str(self.parent), 'deny')])

    def test_delete_rejects_unfinished_quality_and_content_jobs(self):
        admin_service = PlatformService(
            self.service.db, replace(self.service.config, management_password='ops-secret'))
        with admin_service.db.connect() as conn:
            batch_id = conn.execute('''INSERT INTO quality_batches(user_id,endpoint_group_id)
                VALUES(?,1)''', (self.user_id,)).lastrowid
            job_id = conn.execute('''INSERT INTO quality_jobs(user_id,batch_id,dataset_id,
                endpoint_group_id,status) VALUES(?,?,?,1,'pending')''',
                                  (self.user_id, batch_id, self.child_id)).lastrowid
        with self.assertRaisesRegex(ValueError, '质量识别任务'):
            admin_service.delete_registered_subtree(self.user_id, self.parent_id,
                                                    management_access=True)
        with admin_service.db.connect() as conn:
            conn.execute("UPDATE quality_jobs SET status='done' WHERE id=?", (job_id,))
            conn.execute('''INSERT INTO content_jobs(user_id,dataset_id,endpoint_group_id,
                sampling_method,sample_limit,status) VALUES(?,?,1,'file_prefix',10,'paused')''',
                         (self.user_id, self.child_id))
        with self.assertRaisesRegex(ValueError, '内容识别任务'):
            admin_service.delete_registered_subtree(self.user_id, self.parent_id,
                                                    management_access=True)
        self.assertEqual(len(admin_service.datasets(self.user_id)), 3)
        self.assertEqual(admin_service.rules(self.user_id), [])

    def test_active_job_or_foreign_dataset_rolls_back(self):
        with self.service.db.connect() as conn:
            conn.execute("INSERT INTO metadata_jobs(user_id,dataset_id,status) VALUES(?,?,'pending')",
                         (self.user_id, self.child_id))
        with self.assertRaisesRegex(ValueError, '未结束'):
            self.service.unregister_and_blacklist(self.user_id, [self.parent_id])
        self.assertEqual(len(self.service.datasets(self.user_id)), 3)
        self.assertEqual(self.service.rules(self.user_id), [])
        with self.service.db.connect() as conn:
            conn.execute('DELETE FROM user_root_permissions WHERE user_id=?', (self.other_user,))
        with self.assertRaisesRegex(ValueError, '无权访问'):
            self.service.unregister_and_blacklist(self.other_user, [self.parent_id])

    def test_confirm_scan_registrations_keeps_selected_forest(self):
        report = self.service.confirm_scan_registrations(
            self.user_id, [self.parent_id, self.child_id])
        self.assertEqual(report, {'selected': 2, 'unregistered': 1, 'blacklisted': 1})
        self.assertEqual({row['id'] for row in self.service.datasets(self.user_id)},
                         {self.parent_id, self.child_id})
        self.assertEqual([(row['path'], row['kind']) for row in self.service.rules(self.user_id)],
                         [(str(self.other), 'deny')])

    def test_confirm_scan_registrations_requires_selected_ancestors(self):
        with self.assertRaisesRegex(ValueError, '父数据集'):
            self.service.confirm_scan_registrations(self.user_id, [self.child_id, self.other_id])
        self.assertEqual(len(self.service.datasets(self.user_id)), 3)
        self.assertEqual(self.service.rules(self.user_id), [])

    def test_confirm_scan_registrations_rejects_a_stale_list(self):
        with self.assertRaisesRegex(ValueError, '重新打开'):
            self.service.confirm_scan_registrations(
                self.user_id, [self.parent_id, self.child_id],
                [self.parent_id, self.child_id])
        self.assertEqual(len(self.service.datasets(self.user_id)), 3)
        self.assertEqual(self.service.rules(self.user_id), [])

    def test_confirm_scan_registrations_can_clear_all(self):
        report = self.service.confirm_scan_registrations(self.user_id, [])
        self.assertEqual(report, {'selected': 0, 'unregistered': 3, 'blacklisted': 2})
        self.assertEqual(self.service.datasets(self.user_id), [])
        self.assertEqual({(row['path'], row['kind']) for row in self.service.rules(self.user_id)},
                         {(str(self.parent), 'deny'), (str(self.other), 'deny')})

    def test_can_add_root_not_listed_in_yaml(self):
        extra = tempfile.TemporaryDirectory()
        self.addCleanup(extra.cleanup)
        admin_service = PlatformService(
            self.service.db, replace(self.service.config, management_password='ops-secret'))
        admin_service.set_managed_root_permissions(
            self.user_id, 1, self.user_id, [str(self.root), extra.name], management_access=True)
        self.service.add_root(self.user_id, extra.name)
        self.assertIn(str(Path(extra.name).resolve()),
                      [row['path'] for row in self.service.roots(self.user_id)])


if __name__ == '__main__':
    unittest.main()
