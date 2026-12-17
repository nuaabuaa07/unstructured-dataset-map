"""Endpoint batch-test timing and result handling."""

import asyncio
import time
import unittest
from unittest.mock import Mock

from app.ui_operations import _test_one_endpoint


class EndpointBatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_success_and_failure_are_returned_per_endpoint(self):
        service = Mock()

        def probe(uid, group_id, url):
            if url == 'good':
                return 'OK'
            raise ValueError('offline')

        service.test_endpoint.side_effect = probe
        semaphore = asyncio.Semaphore(2)
        results = await asyncio.gather(
            _test_one_endpoint(service, 1, 2, 'good', semaphore),
            _test_one_endpoint(service, 1, 2, 'bad', semaphore))
        self.assertEqual(results, [('good', '可用 · OK'), ('bad', '失败 · offline')])

    async def test_wait_limit_applies_to_each_request_after_semaphore_acquisition(self):
        service = Mock()
        service.test_endpoint.side_effect = lambda *args: time.sleep(0.04)
        semaphore = asyncio.Semaphore(1)
        first, second = await asyncio.gather(
            _test_one_endpoint(service, 1, 2, 'one', semaphore, timeout_seconds=0.01),
            _test_one_endpoint(service, 1, 2, 'two', semaphore, timeout_seconds=0.01))
        self.assertIn('超过 0.01 秒', first[1])
        self.assertIn('超过 0.01 秒', second[1])
        self.assertEqual(service.test_endpoint.call_count, 2)


if __name__ == '__main__':
    unittest.main()
