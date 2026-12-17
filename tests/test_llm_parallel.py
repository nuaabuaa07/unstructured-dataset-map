"""Cancellation behavior for bounded LLM request batches."""

from __future__ import annotations

import threading
import unittest

from app.llm_parallel import completed_batches
from app.scanner import ScanCancelled


class LlmParallelTests(unittest.TestCase):
    def test_abandon_on_cancel_does_not_wait_for_inflight_requests(self):
        started = threading.Event()
        release = threading.Event()
        cancel = threading.Event()
        finished = threading.Event()
        errors: list[Exception] = []

        def request(_: int) -> int:
            started.set()
            release.wait(5)
            return 1

        def consume() -> None:
            try:
                list(completed_batches([1], 1, request, cancel.is_set,
                                       abandon_on_cancel=True))
            except Exception as exc:
                errors.append(exc)
            finally:
                finished.set()

        consumer = threading.Thread(target=consume)
        consumer.start()
        try:
            self.assertTrue(started.wait(2))
            cancel.set()
            self.assertTrue(finished.wait(2), '取消不应等待阻塞中的模型请求')
            self.assertIsInstance(errors[0], ScanCancelled)
        finally:
            release.set()
            consumer.join(5)

    def test_normal_completion_still_waits_for_results(self):
        self.assertEqual(set(completed_batches([1, 2], 2, lambda value: value * 2)),
                         {(1, 2), (2, 4)})


if __name__ == '__main__':
    unittest.main()
