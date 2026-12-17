import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.config import Config
from app.database import Database
from app.services import PlatformService


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        root = base / 'datasets'
        (root / 'sample').mkdir(parents=True)
        (root / 'sample' / 'part.jsonl').write_text('{"text":"hello"}\n', encoding='utf-8')
        config = Config(base, base / 'db.sqlite3', base / 'users', '127.0.0.1', 8790,
                        300, 60, 65536, 65536, (str(root),), '', '', 30)
        self.service = PlatformService(Database(config.database), config)
        self.user_id = self.service.register('report_user', 'strong-password-123')
        self.other_id = self.service.register('other_user', 'strong-password-123')

    def test_scan_report_is_saved_and_scoped_to_user(self):
        self.service.scan(self.user_id)
        progress = self.service.scan_status(self.user_id)
        self.assertEqual(progress['phase'], 'done')
        self.assertEqual(progress['recognized_datasets'], 1)
        self.assertEqual(progress['new_datasets'], 1)
        self.assertEqual(progress['error_count'], 0)
        compact = self.service.datasets_for_exploration(self.user_id)
        self.assertEqual(len(compact), 1)
        self.assertIn('sample_paths', compact[0])
        self.assertNotIn('metadata_details_json', compact[0])
        page = self.service.report_list(self.user_id, 'scan')
        self.assertEqual(len(page['items']), 1)
        self.assertEqual(page['items'][0]['recognized_datasets'], 1)
        report = self.service.report_detail(self.user_id, 'scan', page['items'][0]['id'])
        self.assertEqual(report['payload']['new_datasets'], 1)
        self.assertEqual(report['payload']['roots'][0]['datasets'], 1)
        self.assertEqual(self.service.report_list(self.other_id, 'scan')['items'], [])
        with self.assertRaises(ValueError):
            self.service.report_detail(self.other_id, 'scan', report['id'])

    def test_metadata_report_is_created_only_after_batch_finishes(self):
        self.service.scan(self.user_id)
        dataset_id = self.service.datasets(self.user_id)[0]['id']
        with self.service.db.connect() as conn:
            batch_id = conn.execute('INSERT INTO metadata_batches(user_id,total,remaining) VALUES(?,?,?)',
                                    (self.user_id, 1, 1)).lastrowid
            conn.execute('''INSERT INTO metadata_jobs(user_id,dataset_id,batch_id,status)
                            VALUES(?,?,?,'pending')''', (self.user_id, dataset_id, batch_id))
        self.service._record_metadata_report_if_complete(self.user_id, batch_id)
        self.assertEqual(self.service.report_list(self.user_id, 'metadata')['items'], [])
        with patch('app.metadata.enrich_dataset'):
            self.service.process_one_metadata_job()
        self.service._record_metadata_report_if_complete(self.user_id, batch_id)
        reports = self.service.report_list(self.user_id, 'metadata')['items']
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]['recognized_datasets'], 1)
        self.assertEqual(self.service.report_detail(self.user_id, 'metadata', reports[0]['id'])['payload']['done'], 1)


if __name__ == '__main__':
    unittest.main()
