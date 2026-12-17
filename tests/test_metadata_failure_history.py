from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.config import Config
from app.database import Database
from app.services import PlatformService


class MetadataFailureHistoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        root = base / 'datasets'
        (root / 'corpus').mkdir(parents=True)
        (root / 'corpus' / 'part.jsonl').write_text('{"text":"example"}\n', encoding='utf-8')
        config = Config(base, base / 'db.sqlite3', base / 'users', '127.0.0.1', 8790,
                        300, 60, 65536, 65536, (str(root),), '', '', 30)
        self.service = PlatformService(Database(config.database), config)
        self.user_id = self.service.register('history_owner', 'strong-password-123')
        self.other_id = self.service.register('history_other', 'strong-password-123')
        self.service.scan(self.user_id)
        self.dataset = next(item for item in self.service.datasets(self.user_id)
                            if item['name'] == 'corpus')

    def test_failed_jobs_are_grouped_by_batch_with_paths_and_pagination(self):
        batch_ids = []
        with self.service.db.connect() as conn:
            for index in range(3):
                batch_id = conn.execute('INSERT INTO metadata_batches(user_id,total) VALUES(?,?)',
                                        (self.user_id, 26)).lastrowid
                batch_ids.append(batch_id)
                for job_index in range(25):
                    conn.execute('''INSERT INTO metadata_jobs(user_id,dataset_id,batch_id,status,error)
                                    VALUES(?,?,?,?,?)''',
                                 (self.user_id, self.dataset['id'], batch_id, 'failed',
                                  f'failure-{index}-{job_index}'))
                conn.execute('''INSERT INTO metadata_jobs(user_id,dataset_id,batch_id,status)
                                VALUES(?,?,?,?)''',
                             (self.user_id, self.dataset['id'], batch_id, 'done'))

        first_page = self.service.metadata_failure_history(self.user_id, limit_batches=2)
        self.assertTrue(first_page['has_more_batches'])
        self.assertEqual([item['batch_id'] for item in first_page['batches']],
                         [batch_ids[2], batch_ids[1]])
        self.assertEqual(first_page['batches'][0]['failed_count'], 25)
        self.assertEqual(first_page['batches'][0]['total'], 26)
        self.assertEqual(len(first_page['batches'][0]['failures']), 20)
        self.assertTrue(first_page['batches'][0]['has_more_failures'])
        self.assertEqual(first_page['batches'][0]['failures'][0]['dataset_path'],
                         self.dataset['path'])
        older_page = self.service.metadata_failure_history(
            self.user_id, before_batch_id=batch_ids[1], limit_batches=2)
        self.assertEqual([item['batch_id'] for item in older_page['batches']], [batch_ids[0]])
        self.assertFalse(older_page['has_more_batches'])

        offset_page = self.service.metadata_failure_history(
            self.user_id, offset_batches=2, limit_batches=2)
        self.assertEqual([item['batch_id'] for item in offset_page['batches']], [batch_ids[0]])
        self.assertTrue(offset_page['has_previous_batches'])

        failures = self.service.metadata_batch_failures(self.user_id, batch_ids[2], limit=1)
        self.assertEqual(len(failures['items']), 1)
        self.assertTrue(failures['has_more'])
        older_failure = self.service.metadata_batch_failures(
            self.user_id, batch_ids[2], before_job_id=failures['items'][0]['job_id'], limit=1)
        self.assertEqual(len(older_failure['items']), 1)
        self.assertTrue(older_failure['has_more'])
        offset_failure = self.service.metadata_batch_failures(
            self.user_id, batch_ids[2], offset=1, limit=1)
        self.assertEqual(len(offset_failure['items']), 1)
        self.assertTrue(offset_failure['has_previous'])
        self.assertEqual(self.service.metadata_failure_history(self.other_id)['batches'], [])
        self.assertEqual(self.service.metadata_batch_failures(
            self.other_id, batch_ids[2])['items'], [])


if __name__ == '__main__':
    unittest.main()
