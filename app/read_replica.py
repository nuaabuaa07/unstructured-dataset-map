"""Optional, rotating read-only SQLite memory copies of the local working database."""
from __future__ import annotations

import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from .diagnostics import logger


class ReadReplica:
    def __init__(self, source_path: Path, interval_seconds: int):
        self.source_path = source_path
        self.interval_seconds = interval_seconds
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._source = sqlite3.connect(source_path, check_same_thread=False)
        self._version_conn = sqlite3.connect(source_path, check_same_thread=False)
        self._version_lock = threading.Lock()
        self._active: tuple[str, sqlite3.Connection, int] | None = None
        self._leases: dict[str, int] = {}
        self._retired: dict[str, sqlite3.Connection] = {}
        self._thread = threading.Thread(target=self._run, name='sqlite-read-replica', daemon=True)
        self._thread.start()

    def _version(self) -> int:
        with self._version_lock:
            return self._version_conn.execute('PRAGMA data_version').fetchone()[0]

    def _run(self) -> None:
        while not self._stop.is_set():
            started = time.monotonic()
            uri = f'file:atlas-read-{uuid.uuid4().hex}?mode=memory&cache=shared'
            keeper = sqlite3.connect(uri, uri=True, check_same_thread=False)
            try:
                before = self._version()
                self._source.backup(keeper)
                after = self._version()
                if before != after:
                    logger.info('只读内存副本构建期间数据库发生写入，本轮跳过切换')
                else:
                    keeper.execute('PRAGMA query_only=ON')
                    with self._lock:
                        old = self._active
                        self._active = (uri, keeper, after)
                        if old:
                            if self._leases.get(old[0], 0):
                                self._retired[old[0]] = old[1]
                            else:
                                old[1].close()
                    keeper = None
                    logger.info('只读内存副本切换完成 elapsed_ms=%d interval_seconds=%d',
                                round((time.monotonic() - started) * 1000), self.interval_seconds)
            except Exception:
                logger.exception('只读内存副本刷新失败；查询继续使用本地工作库')
            finally:
                if keeper is not None:
                    keeper.close()
            self._stop.wait(self.interval_seconds)

    @contextmanager
    def connection(self):
        with self._lock:
            active = self._active
            if active:
                self._leases[active[0]] = self._leases.get(active[0], 0) + 1
        if not active:
            yield None
            return
        uri, _, version = active
        conn = None
        try:
            # A write after the copy invalidates it until the next successful refresh.
            if self._version() != version:
                yield None
                return
            conn = sqlite3.connect(uri, uri=True)
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA query_only=ON')
            yield conn
        finally:
            if conn:
                conn.close()
            with self._lock:
                remaining = self._leases[uri] - 1
                if remaining:
                    self._leases[uri] = remaining
                else:
                    del self._leases[uri]
                    retired = self._retired.pop(uri, None)
                    if retired:
                        retired.close()

    def close(self) -> None:
        self._stop.set()
        self._thread.join()
        with self._lock:
            if self._active and not self._leases.get(self._active[0]):
                self._active[1].close()
                self._active = None
            for keeper in self._retired.values():
                keeper.close()
            self._retired.clear()
        self._source.close()
        self._version_conn.close()
