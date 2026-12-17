from __future__ import annotations

import tempfile
import json
import threading
import unittest
from pathlib import Path
from concurrent.futures import Future
from unittest.mock import patch

from app.config import Config
from app.content_fields import ContentCancelled
from app.database import Database
from app.services import PlatformService
from app.task_progress import batch_items, batch_list


class ContentTaskManagementTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        base = Path(self.temporary.name)
        root = base / 'datasets'
        root.mkdir()
        self.config = Config(base, base / 'db.sqlite3', base / 'users', '127.0.0.1',
                             8790, 300, 60, 65536, 65536, (str(root),), '', '', 30)
        self.service = PlatformService(Database(self.config.database), self.config)
        self.user_id = self.service.register('content_user', 'strong-password')
        root_id = self.service.roots(self.user_id)[0]['id']
        with self.service.db.connect() as conn:
            self.dataset_id = conn.execute('''INSERT INTO catalog_datasets(user_id,root_id,path,name)
                VALUES(?,?,?,?)''',
                (self.user_id, root_id, str(root.resolve()), 'dataset')).lastrowid

    def add_job(self, status: str, *, stop_action: str | None = None,
                cancel_requested: int = 0) -> int:
        with self.service.db.connect() as conn:
            return conn.execute('''INSERT INTO content_jobs(user_id,dataset_id,
                endpoint_group_id,sampling_method,sample_limit,status,stop_action,cancel_requested)
                VALUES(?,?,1,'file_prefix',100,?,?,?)''',
                (self.user_id, self.dataset_id, status, stop_action, cancel_requested)).lastrowid

    def statuses(self) -> list[tuple[str, str | None, int]]:
        rows = self.service.db.all('''SELECT status,stop_action,cancel_requested
            FROM content_jobs WHERE user_id=? ORDER BY id''', (self.user_id,))
        return [(row['status'], row['stop_action'], row['cancel_requested']) for row in rows]

    def test_terminate_request_survives_restart_recovery(self):
        self.add_job('pending')
        self.add_job('paused', stop_action='pause', cancel_requested=1)
        self.add_job('running')
        self.assertEqual(self.service.terminate_content_recognition(self.user_id), 3)
        self.assertEqual(self.service.recover_interrupted_content_jobs(), 1)
        self.assertEqual(self.statuses(), [('terminated', 'terminate', 1)] * 3)
        self.assertEqual(self.service.dispatch_content_jobs(), 0)
        self.assertEqual(self.service.terminate_content_recognition(self.user_id), 0)

    def test_pause_then_resume_or_terminate(self):
        self.add_job('pending')
        self.add_job('running')
        self.assertEqual(self.service.pause_content_recognition(self.user_id), 2)
        progress = self.service.content_job_progress(self.user_id, include_jobs=False)
        self.assertEqual(progress['pause_requested'], 1)
        self.assertEqual(self.service.recover_interrupted_content_jobs(), 1)
        self.assertEqual(self.statuses(), [('paused', 'pause', 1)] * 2)
        self.assertEqual(self.service.resume_content_recognition(self.user_id), 2)
        self.assertEqual(self.statuses(), [('pending', None, 0)] * 2)
        self.assertEqual(self.service.terminate_content_recognition(self.user_id), 2)
        self.assertEqual(self.service.dispatch_content_jobs(), 0)

    def test_unrequested_interruption_is_retried(self):
        self.add_job('running')
        self.assertEqual(self.service.recover_interrupted_content_jobs(), 1)
        self.assertEqual(self.statuses(), [('pending', None, 0)])

    def test_progress_status_filter_pages_and_keeps_overall_counts(self):
        for status in ('pending', 'running', 'running', 'paused', 'done', 'failed',
                       'terminated'):
            self.add_job(status)
        running = self.service.content_job_progress(
            self.user_id, page=2, page_size=1, statuses=['running'])
        self.assertEqual((running['total'], running['filtered_total'],
                          running['page_count'], running['page']), (7, 2, 2, 2))
        self.assertEqual([job['status'] for job in running['jobs']], ['running'])
        self.assertEqual(running['counts']['done'], 1)
        combined = self.service.content_job_progress(
            self.user_id, page_size=10, statuses=['pending', 'paused'])
        self.assertEqual(combined['filtered_total'], 2)
        self.assertEqual({job['status'] for job in combined['jobs']}, {'pending', 'paused'})
        empty = self.service.content_job_progress(
            self.user_id, page=99, statuses=['failed'], include_jobs=False)
        self.assertEqual((empty['filtered_total'], empty['page'], empty['jobs']), (1, 1, []))
        other = self.service.register('other_user', 'strong-password')
        self.assertEqual(self.service.content_job_progress(other, statuses=['running'])['total'], 0)
        with self.assertRaisesRegex(ValueError, '状态筛选无效'):
            self.service.content_job_progress(self.user_id, statuses=['unknown'])

    def test_content_results_aggregate_to_parent_without_duplicate_counts(self):
        with self.service.db.connect() as conn:
            for name, counts in (('first', {'zh': 3, 'en': 1}),
                                 ('second', {'zh': 2, 'fr': 2})):
                child_id = conn.execute('''INSERT INTO catalog_datasets(
                    user_id,root_id,parent_id,path,name) VALUES(?,?,?,?,?)''',
                    (self.user_id, self.service.roots(self.user_id)[0]['id'],
                     self.dataset_id, str(Path(self.service.dataset(
                         self.user_id, self.dataset_id)['path']) / name), name)).lastrowid
                job_id = conn.execute('''INSERT INTO content_jobs(user_id,dataset_id,
                    endpoint_group_id,sampling_method,sample_limit,status)
                    VALUES(?,?,1,'file_prefix',4,'done')''',
                    (self.user_id, child_id)).lastrowid
                result_id = conn.execute('''INSERT INTO catalog_content_results(
                    user_id,dataset_id,job_id,sampling_method,sample_limit,sample_size,
                    scanned_records,file_count,field_count,model_name,summary_json,
                    dataset_updated_at,profile_version)
                    VALUES(?,?,?,'file_prefix',4,4,4,1,1,'test','{}','now',2)''',
                    (self.user_id, child_id, job_id)).lastrowid
                conn.execute('''INSERT INTO catalog_content_dimensions(result_id,user_id,
                    field_path,display_name,role,value_type,chart_type,transform,coverage,
                    distinct_count,stats_json) VALUES(?,?,'language','语言','dimension',
                    'string','bar','identity',1,?,?)''',
                    (result_id, self.user_id, len(counts), json.dumps({'values': [
                        {'name': key, 'count': value} for key, value in counts.items()]})))
                if name == 'first':
                    first_id = child_id
        self.service._aggregate_content_ancestors(self.user_id, first_id)
        self.service._aggregate_content_ancestors(self.user_id, first_id)
        overview = self.service.content_result_overview(self.user_id, self.dataset_id)
        self.assertTrue(overview['aggregate'])
        self.assertEqual((overview['covered_children'], overview['total_children']), (2, 2))
        dimensions = self.service.content_dimensions_page(self.user_id, overview['id'])
        self.assertEqual({item['name']: item['count'] for item in dimensions[0]['stats']['values']},
                         {'zh': 5, 'en': 1, 'fr': 2})
        self.assertEqual(self.service.db.one('''SELECT COUNT(*) AS n FROM content_results
            WHERE user_id=? AND dataset_id=?''', (self.user_id, self.dataset_id))['n'], 1)

    def test_dispatch_respects_task_concurrency(self):
        for _ in range(3):
            self.add_job('pending')
        with self.service.db.connect() as conn:
            conn.execute('UPDATE content_jobs SET task_concurrency=2,batch_id=1')
        release = threading.Event()
        with patch.object(self.service, '_process_content_job',
                          side_effect=lambda job: release.wait(5)):
            try:
                self.assertEqual(self.service.dispatch_content_jobs(), 2)
                self.assertEqual(self.service.dispatch_content_jobs(), 0)
                counts = self.service.content_job_progress(self.user_id)['counts']
                self.assertEqual((counts['running'], counts['pending']), (2, 1))
            finally:
                release.set()
                for future in self.service._content_active:
                    future.result(timeout=5)

    def test_new_work_waits_while_pause_or_termination_is_in_progress(self):
        self.add_job('running')
        self.service.pause_content_recognition(self.user_id)
        with patch.object(self.service, 'endpoint_groups', return_value=[
                {'id': 1, 'endpoints': ['http://localhost']}]), \
                patch.object(self.service, '_quality_targets', return_value=[
                    {'id': self.dataset_id}]):
            with self.assertRaisesRegex(ValueError, '正在暂停或终止'):
                self.service.enqueue_content_recognition(self.user_id, 1,
                                                         [self.dataset_id])
        self.assertEqual(len(self.statuses()), 1)

    def test_three_failures_blacklist_and_skip_unless_overridden(self):
        for _ in range(3):
            job_id = self.add_job('running')
            with self.service.db.connect() as conn:
                conn.execute('UPDATE content_jobs SET auto_blacklist=1 WHERE id=?', (job_id,))
            job = dict(self.service.db.one('SELECT * FROM content_jobs WHERE id=?', (job_id,)))
            with patch('app.content_fields.recognize_fields', side_effect=RuntimeError('failed')), \
                    patch('app.services.diagnostic_logger.exception'):
                self.service._process_content_job(job)
        blacklist = self.service.content_blacklist_page(self.user_id)
        self.assertEqual(blacklist['total'], 1)
        self.assertEqual(blacklist['rows'][0]['failure_count'], 3)
        with patch.object(self.service, 'endpoint_groups', return_value=[
                {'id': 1, 'endpoints': ['http://localhost']}]), \
                patch.object(self.service, '_quality_targets', return_value=[
                    {'id': self.dataset_id}]):
            skipped = self.service.enqueue_content_recognition(
                self.user_id, 1, [self.dataset_id], skip_recognized=False)
            self.assertEqual((skipped['queued'], skipped['skipped_blacklist']), (0, 1))
            allowed = self.service.enqueue_content_recognition(
                self.user_id, 1, [self.dataset_id], skip_recognized=False,
                skip_blacklist=False)
            self.assertEqual(allowed['queued'], 1)

    def test_batch_history_is_scoped_and_filters_active_children(self):
        with self.service.db.connect() as conn:
            conn.execute('''INSERT INTO content_jobs(user_id,dataset_id,endpoint_group_id,
                sampling_method,sample_limit,batch_id,status) VALUES(?,?,1,'file_prefix',100,7,'running')''',
                (self.user_id, self.dataset_id))
            conn.execute('''INSERT INTO content_jobs(user_id,dataset_id,endpoint_group_id,
                sampling_method,sample_limit,batch_id,status) VALUES(?,?,1,'file_prefix',100,7,'pending')''',
                (self.user_id, self.dataset_id))
        batches = batch_list(self.service, self.user_id, 'content')
        self.assertEqual([(batch['id'], batch['total'], batch['status']) for batch in batches],
                         [(7, 2, 'running')])
        self.assertEqual([job['status'] for job in batch_items(
            self.service, self.user_id, 'content', 7, statuses=['running'])], ['running'])
        other = self.service.register('other_user', 'strong-password')
        self.assertEqual(batch_list(self.service, other, 'content'), [])

    def test_scan_resume_keeps_one_history_entry(self):
        result = [{'root': '/tmp/example', 'datasets': 1}]
        self.service._record_scan_report(self.user_id, 'same-scan', '2026-11-16 00:00:00',
                                         'error', result, 1, 'temporary error')
        self.service._record_scan_report(self.user_id, 'same-scan', '2026-11-16 00:00:00',
                                         'done', result, 2)
        batches = batch_list(self.service, self.user_id, 'scan')
        self.assertEqual(len(batches), 1)
        self.assertEqual(batches[0]['status'], 'done')

    def test_priority_batch_waits_for_running_job_then_precedes_pending(self):
        with self.service.db.connect() as conn:
            conn.execute('''INSERT INTO content_jobs(user_id,dataset_id,endpoint_group_id,
                sampling_method,sample_limit,batch_id,status) VALUES(?,?,1,'file_prefix',100,1,'running')''',
                (self.user_id, self.dataset_id))
            conn.execute('''INSERT INTO content_jobs(user_id,dataset_id,endpoint_group_id,
                sampling_method,sample_limit,batch_id,status) VALUES(?,?,1,'file_prefix',100,1,'pending')''',
                (self.user_id, self.dataset_id))
            urgent = conn.execute('''INSERT INTO content_jobs(user_id,dataset_id,endpoint_group_id,
                sampling_method,sample_limit,batch_id,status,priority)
                VALUES(?,?,1,'file_prefix',100,2,'pending',1)''',
                (self.user_id, self.dataset_id)).lastrowid
        with patch.object(self.service._content_executor, 'submit', return_value=Future()):
            self.assertEqual(self.service.dispatch_content_jobs(), 0)
            with self.service.db.connect() as conn:
                conn.execute("UPDATE content_jobs SET status='done' WHERE batch_id=1 AND status='running'")
            self.assertEqual(self.service.dispatch_content_jobs(), 1)
        self.assertEqual(self.service.db.one('SELECT status FROM content_jobs WHERE id=?',
                                             (urgent,))['status'], 'running')

    def test_terminate_overrides_pause_during_worker_cleanup(self):
        job_id = self.add_job('running', stop_action='pause', cancel_requested=1)
        job = dict(self.service.db.one('SELECT * FROM content_jobs WHERE id=?', (job_id,)))
        original_one = self.service.db.one
        terminated = False

        def read_then_terminate(sql, params=()):
            nonlocal terminated
            row = original_one(sql, params)
            if 'SELECT stop_action FROM content_jobs' in sql and not terminated:
                terminated = True
                self.service.terminate_content_recognition(self.user_id)
            return row

        with patch('app.content_fields.recognize_fields', side_effect=ContentCancelled()), \
                patch.object(self.service.db, 'one', side_effect=read_then_terminate):
            self.service._process_content_job(job)
        self.assertTrue(terminated)
        self.assertEqual(self.statuses(), [('terminated', 'terminate', 1)])

    def test_termination_is_in_local_snapshot_before_restart(self):
        base = Path(self.temporary.name)
        local_path = base / 'local.sqlite3'
        snapshot_path = base / 'snapshot.sqlite3'
        live = Database(base / 'source.sqlite3', local_path=local_path,
                        snapshot_path=snapshot_path)
        service = PlatformService(live, self.config)
        user_id = service.register('snapshot_user', 'strong-password')
        root_id = service.roots(user_id)[0]['id']
        with live.connect() as conn:
            dataset_id = conn.execute('''INSERT INTO catalog_datasets(user_id,root_id,path,name)
                VALUES(?,?,?,?)''',
                (user_id, root_id, str((base / 'datasets').resolve()), 'dataset')).lastrowid
            conn.execute('''INSERT INTO content_jobs(user_id,dataset_id,endpoint_group_id,
                sampling_method,sample_limit,status)
                VALUES(?,?,1,'file_prefix',100,'running')''', (user_id, dataset_id))
        self.assertEqual(service.terminate_content_recognition(user_id), 1)
        self.assertTrue(snapshot_path.is_file())
        live.snapshot(final=True)

        restored = Database(base / 'source.sqlite3', local_path=local_path,
                            snapshot_path=snapshot_path)
        restarted_service = PlatformService(restored, self.config)
        self.assertEqual(restarted_service.recover_interrupted_content_jobs(), 1)
        row = restored.one('SELECT status,stop_action FROM content_jobs WHERE user_id=?', (user_id,))
        self.assertEqual((row['status'], row['stop_action']), ('terminated', 'terminate'))
        self.assertEqual(restarted_service.dispatch_content_jobs(), 0)
        restored.snapshot(final=True)


if __name__ == '__main__':
    unittest.main()
