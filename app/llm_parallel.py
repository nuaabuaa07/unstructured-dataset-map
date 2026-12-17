"""Bounded, cooperative parallelism for scan-time LLM batches."""

from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from collections.abc import Callable, Iterable, Iterator
from typing import TypeVar

from .scanner import ScanCancelled

T = TypeVar('T')
R = TypeVar('R')


def completed_batches(items: Iterable[T], workers: int, process: Callable[[T], R],
                      cancelled: Callable[[], bool] | None = None, *,
                      abandon_on_cancel: bool = False) -> Iterator[tuple[T, R]]:
    """Yield finished requests; never queue more work than there are workers."""
    source = iter(items)
    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix='scan-llm')
    pending = {}
    abandoned = False

    def submit_next() -> bool:
        if cancelled and cancelled():
            raise ScanCancelled('用户已停止路径扫描')
        try:
            item = next(source)
        except StopIteration:
            return False
        pending[pool.submit(process, item)] = item
        return True

    try:
        for _ in range(workers):
            if not submit_next():
                break
        while pending:
            if cancelled and cancelled():
                raise ScanCancelled('用户已停止路径扫描')
            done, _ = wait(pending, timeout=0.2, return_when=FIRST_COMPLETED)
            for future in done:
                item = pending.pop(future)
                result = future.result()
                if cancelled and cancelled():
                    raise ScanCancelled('用户已停止路径扫描')
                yield item, result
                submit_next()
    except BaseException:
        for future in pending:
            future.cancel()
        abandoned = bool(abandon_on_cancel and cancelled and cancelled())
        raise
    finally:
        pool.shutdown(wait=not abandoned, cancel_futures=abandoned)
