from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from pathlib import Path
from queue import Empty, Full, LifoQueue
from typing import Iterator

from .diagnostics import logger as diagnostic_logger
from .read_replica import ReadReplica
from .shared_catalog import SHARED_TABLES, migrate_shared_catalog


SQLITE_BUSY_TIMEOUT_SECONDS = 60
SQLITE_IDLE_POOL_SIZE = 32
SQL_LOG_INTERVAL_SECONDS = 30
SQL_SLOW_SECONDS = 1


class _SqlDiagnostics:
    """Aggregate statement timings without logging values or flooding task logs."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.window_start = time.monotonic()
        self.stats: dict[str, list] = {}
        self.slow_logged: set[str] = set()

    def record(self, sql: str, operation: str, elapsed: float, *, failed: bool = False) -> None:
        # SQL literals may contain dataset paths, credentials or generated content.
        safe = re.sub(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"", '?', sql)
        safe = re.sub(r'\b\d+(?:\.\d+)?\b', '?', safe)
        safe = ' '.join(safe.split())
        name = hashlib.sha256((operation + safe).encode()).hexdigest()[:12]
        now = time.monotonic()
        with self.lock:
            if now - self.window_start >= SQL_LOG_INTERVAL_SECONDS:
                ranked = sorted(self.stats.items(), key=lambda item: item[1][1], reverse=True)
                for offset in range(0, len(ranked), 20):
                    batch = [dict(id=key, operation=value[5], count=value[0],
                                  total_ms=round(value[1] * 1000), max_ms=round(value[2] * 1000),
                                  errors=value[3], sql=value[4])
                             for key, value in ranked[offset:offset + 20]]
                    diagnostic_logger.info('SQL 汇总 batch=%d/%d statements=%s', offset // 20 + 1,
                                           (len(ranked) + 19) // 20,
                                           json.dumps(batch, ensure_ascii=False))
                self.stats.clear()
                self.slow_logged.clear()
                self.window_start = now
            if name not in self.stats and len(self.stats) >= 500:
                name, safe = 'other', '<超过 500 种 SQL 模板>'
            entry = self.stats.setdefault(name, [0, 0.0, 0.0, 0, safe[:240], operation])
            entry[0] += 1
            entry[1] += elapsed
            entry[2] = max(entry[2], elapsed)
            entry[3] += int(failed)
            if (elapsed >= SQL_SLOW_SECONDS or failed) and name not in self.slow_logged:
                diagnostic_logger.warning('SQL 慢查询 id=%s operation=%s elapsed_ms=%d failed=%s sql=%s',
                                          name, operation, round(elapsed * 1000), failed, safe[:240])
                self.slow_logged.add(name)


_sql_diagnostics = _SqlDiagnostics()


class _DiagnosticCursor(sqlite3.Cursor):
    def execute(self, sql, parameters=(), /):
        started = time.monotonic()
        try:
            result = super().execute(sql, parameters)
        except Exception:
            _sql_diagnostics.record(sql, 'execute', time.monotonic() - started, failed=True)
            raise
        _sql_diagnostics.record(sql, 'execute', time.monotonic() - started)
        return result

    def executemany(self, sql, parameters, /):
        started = time.monotonic()
        try:
            result = super().executemany(sql, parameters)
        except Exception:
            _sql_diagnostics.record(sql, 'executemany', time.monotonic() - started, failed=True)
            raise
        _sql_diagnostics.record(sql, 'executemany', time.monotonic() - started)
        return result


class _DiagnosticConnection(sqlite3.Connection):
    def cursor(self, factory=None):
        return super().cursor(factory or _DiagnosticCursor)

    def execute(self, sql, parameters=(), /):
        return self.cursor().execute(sql, parameters)

    def executemany(self, sql, parameters, /):
        return self.cursor().executemany(sql, parameters)

    def executescript(self, sql, /):
        started = time.monotonic()
        try:
            result = super().executescript(sql)
        except Exception:
            _sql_diagnostics.record('<SQL script>', 'executescript', time.monotonic() - started,
                                    failed=True)
            raise
        _sql_diagnostics.record('<SQL script>', 'executescript', time.monotonic() - started)
        return result

    def commit(self):
        started = time.monotonic()
        try:
            result = super().commit()
        except Exception:
            _sql_diagnostics.record('COMMIT', 'commit', time.monotonic() - started, failed=True)
            raise
        _sql_diagnostics.record('COMMIT', 'commit', time.monotonic() - started)
        return result


SCHEMA = '''
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  password_updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  auth_version INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS user_settings (
  user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
  vllm_endpoint TEXT NOT NULL DEFAULT '', vllm_model TEXT NOT NULL DEFAULT '',
  vllm_api_key TEXT NOT NULL DEFAULT '', scan_enabled INTEGER NOT NULL DEFAULT 1,
  scan_interval_seconds INTEGER NOT NULL DEFAULT 300,
  auto_metadata INTEGER NOT NULL DEFAULT 0,
  metadata_mode TEXT NOT NULL DEFAULT 'missing',
  scan_llm_concurrency INTEGER NOT NULL DEFAULT 0,
  metadata_llm_concurrency INTEGER NOT NULL DEFAULT 0,
  metadata_paused INTEGER NOT NULL DEFAULT 0,
  propella_config_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS roots (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  path TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
  last_scan_at TEXT, last_scan_error TEXT, UNIQUE(user_id,path)
);
CREATE TABLE IF NOT EXISTS user_root_permissions (
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  path TEXT NOT NULL, granted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY(user_id,path)
);
CREATE TABLE IF NOT EXISTS path_rules (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  path TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('allow','deny')),
  UNIQUE(user_id,path,kind)
);
CREATE TABLE IF NOT EXISTS datasets (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  root_id INTEGER NOT NULL REFERENCES roots(id) ON DELETE CASCADE,
  path TEXT NOT NULL, name TEXT NOT NULL, name_zh TEXT NOT NULL DEFAULT '',
  parent_id INTEGER REFERENCES datasets(id) ON DELETE SET NULL,
  level INTEGER NOT NULL DEFAULT 1, direct_bytes INTEGER NOT NULL DEFAULT 0,
  total_bytes INTEGER NOT NULL DEFAULT 0, file_count INTEGER NOT NULL DEFAULT 0,
  direct_files INTEGER NOT NULL DEFAULT 0, data_file_count INTEGER NOT NULL DEFAULT 0,
  direct_data_files INTEGER NOT NULL DEFAULT 0, formats TEXT NOT NULL DEFAULT '[]',
  format_bytes_json TEXT NOT NULL DEFAULT '{}',
  sample_paths TEXT NOT NULL DEFAULT '[]',
  readme_path TEXT, description TEXT NOT NULL DEFAULT '', tags_json TEXT NOT NULL DEFAULT '{}',
  metadata_source TEXT NOT NULL DEFAULT '', metadata_updated_at TEXT,
  discovery_source TEXT NOT NULL DEFAULT 'auto', status TEXT NOT NULL DEFAULT 'active',
  directory_created_at REAL, directory_creation_checked_at TEXT,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  UNIQUE(user_id,path)
);
CREATE INDEX IF NOT EXISTS idx_datasets_user_parent ON datasets(user_id,parent_id);
CREATE INDEX IF NOT EXISTS idx_datasets_user_name ON datasets(user_id,name);
CREATE TABLE IF NOT EXISTS groups (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  parent_id INTEGER REFERENCES groups(id) ON DELETE CASCADE,
  name TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS group_items (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
  path TEXT NOT NULL, item_kind TEXT NOT NULL CHECK(item_kind IN ('directory','dataset')),
  UNIQUE(user_id,group_id,path,item_kind)
);
CREATE TABLE IF NOT EXISTS sql_exploration_history (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  target_path TEXT NOT NULL, target_name TEXT NOT NULL DEFAULT '',
  question TEXT NOT NULL DEFAULT '', sql_text TEXT NOT NULL,
  result_json TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_sql_exploration_history_user_time
  ON sql_exploration_history(user_id,created_at DESC,id DESC);
CREATE TABLE IF NOT EXISTS metadata_snapshots (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  dataset_id INTEGER NOT NULL REFERENCES datasets(id) ON DELETE CASCADE,
  description TEXT NOT NULL, tags_json TEXT NOT NULL, metadata_source TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS metadata_runs (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  dataset_id INTEGER NOT NULL REFERENCES datasets(id) ON DELETE CASCADE,
  schema_version TEXT NOT NULL, prompt_version TEXT NOT NULL,
  model_name TEXT NOT NULL, endpoint_group_id INTEGER,
  metadata_input_hash TEXT NOT NULL, system_prompt TEXT NOT NULL,
  user_prompt TEXT NOT NULL, schema_snapshot_json TEXT NOT NULL,
  input_snapshot_json TEXT NOT NULL, raw_response TEXT NOT NULL,
  final_result_json TEXT NOT NULL, generated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_metadata_runs_dataset ON metadata_runs(user_id,dataset_id,id);
CREATE TABLE IF NOT EXISTS favorites (
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  dataset_id INTEGER NOT NULL REFERENCES datasets(id) ON DELETE CASCADE,
  PRIMARY KEY(user_id,dataset_id)
);
CREATE TABLE IF NOT EXISTS metadata_jobs (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  workflow_id INTEGER,
  dataset_id INTEGER NOT NULL REFERENCES datasets(id) ON DELETE CASCADE,
  force INTEGER NOT NULL DEFAULT 0, keep_snapshot INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'pending', error TEXT,
  cancel_requested INTEGER NOT NULL DEFAULT 0,
  cancel_group_id TEXT,
  stop_action TEXT,
  llm_concurrency INTEGER NOT NULL DEFAULT 0,
  retry_count INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, started_at TEXT, finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_metadata_jobs_status ON metadata_jobs(status,id);
CREATE TABLE IF NOT EXISTS metadata_job_logs (
  id INTEGER PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  job_id INTEGER NOT NULL REFERENCES metadata_jobs(id) ON DELETE CASCADE,
  level TEXT NOT NULL,
  message TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f','now'))
);
CREATE INDEX IF NOT EXISTS idx_metadata_job_logs_user_job ON metadata_job_logs(user_id,job_id,id);
CREATE TABLE IF NOT EXISTS quality_batches (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  recognizer TEXT NOT NULL DEFAULT 'propella', endpoint_group_id INTEGER NOT NULL,
  auto_blacklist INTEGER NOT NULL DEFAULT 0,
  total INTEGER NOT NULL DEFAULT 0, remaining INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS quality_jobs (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  workflow_id INTEGER,
  batch_id INTEGER NOT NULL REFERENCES quality_batches(id) ON DELETE CASCADE,
  dataset_id INTEGER NOT NULL REFERENCES datasets(id) ON DELETE CASCADE,
  endpoint_group_id INTEGER NOT NULL, sample_limit INTEGER NOT NULL DEFAULT 100000,
  sampling_method TEXT NOT NULL DEFAULT 'file_prefix',
  llm_concurrency INTEGER NOT NULL DEFAULT 1,
  priority INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'pending', stage TEXT NOT NULL DEFAULT '等待执行',
  scanned_records INTEGER NOT NULL DEFAULT 0, sampled_records INTEGER NOT NULL DEFAULT 0,
  annotated_records INTEGER NOT NULL DEFAULT 0, failed_records INTEGER NOT NULL DEFAULT 0,
  cancel_requested INTEGER NOT NULL DEFAULT 0, stop_action TEXT, pause_group_id TEXT,
  error TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  started_at TEXT, finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_quality_jobs_status ON quality_jobs(status,id);
CREATE INDEX IF NOT EXISTS idx_quality_jobs_batch ON quality_jobs(user_id,batch_id,status);
CREATE TABLE IF NOT EXISTS quality_blacklist (
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  dataset_id INTEGER NOT NULL REFERENCES datasets(id) ON DELETE CASCADE,
  failure_count INTEGER NOT NULL, last_error TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY(user_id,dataset_id)
);
CREATE TABLE IF NOT EXISTS quality_results (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  dataset_id INTEGER NOT NULL REFERENCES datasets(id) ON DELETE CASCADE,
  recognizer TEXT NOT NULL, endpoint_group_id INTEGER NOT NULL, model_name TEXT NOT NULL,
  result_kind TEXT NOT NULL CHECK(result_kind IN ('direct','aggregate')),
  sample_size INTEGER NOT NULL DEFAULT 0, source_records INTEGER NOT NULL DEFAULT 0,
  valid_annotations INTEGER NOT NULL DEFAULT 0, failed_annotations INTEGER NOT NULL DEFAULT 0,
  covered_children INTEGER NOT NULL DEFAULT 0, total_children INTEGER NOT NULL DEFAULT 0,
  stats_json TEXT NOT NULL DEFAULT '{}', asset_path TEXT,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  UNIQUE(user_id,dataset_id,recognizer,endpoint_group_id,model_name)
);
CREATE INDEX IF NOT EXISTS idx_quality_results_dataset
  ON quality_results(user_id,dataset_id,recognizer,updated_at);
CREATE TABLE IF NOT EXISTS content_batches (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_content_batches_user ON content_batches(user_id,id);
CREATE TABLE IF NOT EXISTS content_jobs (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  workflow_id INTEGER,
  batch_id INTEGER,
  dataset_id INTEGER NOT NULL REFERENCES datasets(id) ON DELETE CASCADE,
  endpoint_group_id INTEGER NOT NULL, sampling_method TEXT NOT NULL,
  sample_limit INTEGER NOT NULL, task_concurrency INTEGER NOT NULL DEFAULT 1,
  skip_blacklist INTEGER NOT NULL DEFAULT 0, auto_blacklist INTEGER NOT NULL DEFAULT 0,
  priority INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'pending',
  stage TEXT NOT NULL DEFAULT '等待执行', scanned_records INTEGER NOT NULL DEFAULT 0,
  sampled_records INTEGER NOT NULL DEFAULT 0, cancel_requested INTEGER NOT NULL DEFAULT 0,
  stop_action TEXT, error TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  started_at TEXT, finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_content_jobs_user_status ON content_jobs(user_id,status,id);
CREATE INDEX IF NOT EXISTS idx_content_jobs_user_page ON content_jobs(user_id,id DESC);
CREATE TABLE IF NOT EXISTS content_blacklist (
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  dataset_id INTEGER NOT NULL REFERENCES datasets(id) ON DELETE CASCADE,
  failure_count INTEGER NOT NULL DEFAULT 0, last_error TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY(user_id,dataset_id)
);
CREATE TABLE IF NOT EXISTS content_results (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  dataset_id INTEGER NOT NULL REFERENCES datasets(id) ON DELETE CASCADE,
  job_id INTEGER NOT NULL REFERENCES content_jobs(id) ON DELETE CASCADE,
  sampling_method TEXT NOT NULL, sample_limit INTEGER NOT NULL,
  sample_size INTEGER NOT NULL, scanned_records INTEGER NOT NULL,
  file_count INTEGER NOT NULL, field_count INTEGER NOT NULL,
  model_name TEXT NOT NULL DEFAULT '', summary_json TEXT NOT NULL DEFAULT '{}',
  dataset_updated_at TEXT NOT NULL, profile_version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_content_results_dataset ON content_results(user_id,dataset_id,id DESC);
CREATE TABLE IF NOT EXISTS content_dimensions (
  id INTEGER PRIMARY KEY, result_id INTEGER NOT NULL REFERENCES content_results(id) ON DELETE CASCADE,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  field_path TEXT NOT NULL, display_name TEXT NOT NULL,
  role TEXT NOT NULL, value_type TEXT NOT NULL, chart_type TEXT NOT NULL,
  transform TEXT NOT NULL, coverage REAL NOT NULL, distinct_count INTEGER NOT NULL,
  sql_text TEXT NOT NULL DEFAULT '', explanation TEXT NOT NULL DEFAULT '',
  stats_json TEXT NOT NULL DEFAULT '{}', priority INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_content_dimensions_page ON content_dimensions(user_id,result_id,priority DESC,id);
CREATE TABLE IF NOT EXISTS scan_checkpoints (
  user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
  payload_json TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'active',
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS registration_workflows (
  id INTEGER PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  path TEXT NOT NULL,
  stages_json TEXT NOT NULL,
  options_json TEXT NOT NULL,
  stage_index INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'pending',
  stage_status TEXT NOT NULL DEFAULT 'pending',
  stage_summary_json TEXT NOT NULL DEFAULT '{}',
  error TEXT,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  started_at TEXT,
  finished_at TEXT,
  updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_registration_workflows_user
  ON registration_workflows(user_id,id DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_registration_workflows_active_path
  ON registration_workflows(user_id,path)
  WHERE status IN ('pending','running','pausing','paused','terminating');
CREATE TABLE IF NOT EXISTS scan_reports (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  started_at TEXT NOT NULL, finished_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  status TEXT NOT NULL, payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_scan_reports_user ON scan_reports(user_id,id);
CREATE TABLE IF NOT EXISTS metadata_reports (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  batch_id INTEGER NOT NULL, finished_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  payload_json TEXT NOT NULL, UNIQUE(user_id,batch_id)
);
CREATE INDEX IF NOT EXISTS idx_metadata_reports_user ON metadata_reports(user_id,id);
CREATE TABLE IF NOT EXISTS endpoint_groups (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  name TEXT NOT NULL, model TEXT NOT NULL, api_key TEXT NOT NULL DEFAULT '',
  endpoints_json TEXT NOT NULL DEFAULT '[]', next_index INTEGER NOT NULL DEFAULT 0,
  disable_thinking INTEGER NOT NULL DEFAULT 0,
  system_type TEXT NOT NULL DEFAULT 'system2' CHECK(system_type IN ('system1','system2')),
  UNIQUE(user_id,name)
);
CREATE TABLE IF NOT EXISTS endpoint_group_presets_applied (
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  preset_name TEXT NOT NULL,
  applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY(user_id,preset_name)
);
CREATE TABLE IF NOT EXISTS automation_settings (
  user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
  enabled INTEGER NOT NULL DEFAULT 0,
  interval_seconds INTEGER NOT NULL DEFAULT 300,
  scan_use_llm INTEGER NOT NULL DEFAULT 0,
  scan_llm_detect INTEGER NOT NULL DEFAULT 0,
  scan_llm_group_id INTEGER,
  scan_skip_existing INTEGER NOT NULL DEFAULT 1,
  scan_whitelist_only INTEGER NOT NULL DEFAULT 0,
  scan_llm_concurrency INTEGER NOT NULL DEFAULT 0,
  metadata_after_scan INTEGER NOT NULL DEFAULT 0,
  metadata_mode TEXT NOT NULL DEFAULT 'missing',
  metadata_llm_group_id INTEGER,
  metadata_llm_concurrency INTEGER NOT NULL DEFAULT 0,
  last_run_at TEXT,
  last_error TEXT
);
CREATE TABLE IF NOT EXISTS scan_rejections (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  root_id INTEGER NOT NULL REFERENCES roots(id) ON DELETE CASCADE,
  path TEXT NOT NULL, reason TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_scan_rejections_user ON scan_rejections(user_id,id);
CREATE TABLE IF NOT EXISTS whitelist_snapshots (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  name TEXT NOT NULL, paths_json TEXT NOT NULL, path_count INTEGER NOT NULL,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_whitelist_snapshots_user ON whitelist_snapshots(user_id,id DESC);
CREATE TABLE IF NOT EXISTS lineage_imports (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  filename TEXT NOT NULL, row_count INTEGER NOT NULL DEFAULT 0,
  matched_count INTEGER NOT NULL DEFAULT 0,
  llm_group_id INTEGER, llm_model TEXT NOT NULL DEFAULT '',
  llm_status TEXT NOT NULL DEFAULT 'not_used',
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_lineage_imports_user ON lineage_imports(user_id,id);
CREATE TABLE IF NOT EXISTS lineage_items (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  import_id INTEGER NOT NULL REFERENCES lineage_imports(id) ON DELETE CASCADE,
  sheet_name TEXT NOT NULL, row_number INTEGER NOT NULL,
  category TEXT NOT NULL DEFAULT '', language TEXT NOT NULL DEFAULT '',
  dataset_name TEXT NOT NULL DEFAULT '', version TEXT NOT NULL DEFAULT '',
  current_step TEXT NOT NULL DEFAULT '',
  subset_name TEXT NOT NULL DEFAULT '', file_format TEXT NOT NULL DEFAULT '',
  size_text TEXT NOT NULL DEFAULT '', storage_path TEXT NOT NULL DEFAULT '',
  source_path TEXT NOT NULL DEFAULT '', processes_json TEXT NOT NULL DEFAULT '[]',
  details_json TEXT NOT NULL DEFAULT '{}', raw_rows_json TEXT NOT NULL DEFAULT '[]',
  field_overrides_json TEXT NOT NULL DEFAULT '{}',
  node_origin TEXT NOT NULL DEFAULT 'excel',
  parent_item_id INTEGER REFERENCES lineage_items(id) ON DELETE SET NULL,
  upstream_dataset_id INTEGER REFERENCES datasets(id) ON DELETE SET NULL,
  parent_method TEXT NOT NULL DEFAULT '', parent_reason TEXT NOT NULL DEFAULT '',
  matched_dataset_id INTEGER REFERENCES datasets(id) ON DELETE SET NULL,
  match_method TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_lineage_items_import ON lineage_items(user_id,import_id,id);
CREATE INDEX IF NOT EXISTS idx_lineage_items_dataset ON lineage_items(user_id,matched_dataset_id);
'''


class Database:
    def __init__(self, path: Path, *, in_memory: bool = False,
                 local_path: Path | None = None, snapshot_path: Path | None = None):
        if in_memory and local_path is not None:
            raise ValueError('内存模式和本地快照模式不能同时启用')
        self.path = path
        self.in_memory = in_memory
        self.local_path = local_path
        self.active_path = local_path or path
        self.snapshot_path = snapshot_path or path.with_name(path.name + '.snapshot')
        self._snapshot_work_dir = self.snapshot_path.parent / f'.{self.snapshot_path.name}.work'
        self._gate = threading.RLock()
        self._snapshot_lock = threading.Lock()
        self._sessions = threading.Condition()
        self._active_sessions = 0
        self._closing = False
        self._closed = False
        self._keeper: sqlite3.Connection | None = None
        # Only idle connections are pooled. Active connections are never shared;
        # an unbounded active count avoids deadlocking nested database calls.
        self._idle_connections: LifoQueue[sqlite3.Connection] = LifoQueue(SQLITE_IDLE_POOL_SIZE)
        self._checkout_slots = threading.BoundedSemaphore(SQLITE_IDLE_POOL_SIZE)
        self._checkout_depth = threading.local()
        self._journal_lock = threading.Lock()
        self._journal_ready = local_path is not None or in_memory
        self._lock_fd: int | None = None
        self._memory_uri = f'file:atlas-{uuid.uuid4().hex}?mode=memory&cache=shared'
        self._read_replica: ReadReplica | None = None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if in_memory or local_path is not None:
            self.snapshot_path.parent.mkdir(parents=True, exist_ok=True)
            lock_path = self.snapshot_path.with_name(self.snapshot_path.name + '.lock')
            self._lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                os.close(self._lock_fd)
                self._lock_fd = None
                raise RuntimeError(f'已有服务实例正在使用数据库快照：{lock_path}') from exc
            self._prepare_snapshot_work_dir()
        if local_path is not None:
            local_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if local_path.parent.stat().st_mode & 0o077:
                raise RuntimeError(f'本地数据库目录必须仅当前用户可访问（权限 0700）：{local_path.parent}')
            source_path = self.snapshot_path
            previous_files = [Path(str(local_path) + suffix) for suffix in ('', '-wal', '-shm')]
            if any(previous.exists() for previous in previous_files):
                backup_dir = (local_path.parent / f'.{local_path.name}.backups' /
                              f'{time.strftime("%Y%m%d-%H%M%S")}-{uuid.uuid4().hex}')
                backup_dir.mkdir(parents=True, mode=0o700)
                for previous in previous_files:
                    if previous.exists():
                        saved = backup_dir / previous.name
                        previous.rename(saved)
                        diagnostic_logger.warning('保留上次本地数据库文件：%s', saved)
            if source_path.exists():
                temporary = local_path.with_name(f'.{local_path.name}.{uuid.uuid4().hex}.restore')
                try:
                    source = sqlite3.connect(f'file:{source_path}?mode=ro', uri=True,
                                             timeout=SQLITE_BUSY_TIMEOUT_SECONDS)
                    try:
                        self._verify(source, f'数据库恢复来源校验失败：{source_path}')
                        target = sqlite3.connect(temporary)
                        try:
                            source.backup(target)
                            target.commit()
                            target.execute('PRAGMA journal_mode=DELETE')
                            self._verify(target, '本地恢复文件校验失败')
                        finally:
                            target.close()
                    finally:
                        source.close()
                    os.chmod(temporary, 0o600)
                    os.replace(temporary, local_path)
                finally:
                    temporary.unlink(missing_ok=True)
                    Path(str(temporary) + '-wal').unlink(missing_ok=True)
                    Path(str(temporary) + '-shm').unlink(missing_ok=True)
                diagnostic_logger.info('本地数据库已从项目目录恢复 source=%s local=%s', source_path, local_path)
            else:
                diagnostic_logger.warning('项目快照不存在；创建全新本地数据库 snapshot=%s local=%s',
                                          source_path, local_path)
            conn = sqlite3.connect(local_path)
            try:
                conn.execute('PRAGMA journal_mode=WAL')
            finally:
                conn.close()
            os.chmod(local_path, 0o600)
        if in_memory:
            self._keeper = sqlite3.connect(self._memory_uri, uri=True, check_same_thread=False)
            source_path = self.snapshot_path if self.snapshot_path.exists() else self.path
            if source_path.exists():
                try:
                    source = sqlite3.connect(source_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)
                    try:
                        check = source.execute('PRAGMA quick_check').fetchone()
                        if not check or check[0] != 'ok':
                            raise RuntimeError(f'数据库快照校验失败：{source_path}')
                        source.backup(self._keeper)
                    finally:
                        source.close()
                except Exception:
                    self._keeper.close()
                    self._keeper = None
                    os.close(self._lock_fd)
                    self._lock_fd = None
                    raise
                diagnostic_logger.info('内存数据库已从 %s 恢复', source_path)
        with self.connect() as conn:
            schema = SCHEMA
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                            "AND name='catalog_datasets'").fetchone():
                for table in SHARED_TABLES:
                    schema = schema.replace(f' ON {table}(', f' ON catalog_{table}(')
            conn.executescript(schema)
            user_columns = {row['name'] for row in conn.execute('PRAGMA table_info(users)')}
            if 'password_updated_at' not in user_columns:
                conn.execute('ALTER TABLE users ADD COLUMN password_updated_at TEXT')
                conn.execute('UPDATE users SET password_updated_at=created_at')
            if 'auth_version' not in user_columns:
                conn.execute('ALTER TABLE users ADD COLUMN auth_version INTEGER NOT NULL DEFAULT 1')
            # Existing root selections were the only previous visibility boundary.
            # Seed permissions once; revoked permissions must not return at restart.
            migration = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                     "AND name='root_permission_migrations'").fetchone()
            if not migration:
                conn.execute('CREATE TABLE root_permission_migrations (id INTEGER PRIMARY KEY)')
                conn.execute('INSERT INTO user_root_permissions(user_id,path) '
                             'SELECT user_id,path FROM roots')
                conn.execute('INSERT INTO root_permission_migrations(id) VALUES(1)')
            settings_columns = {row['name'] for row in conn.execute('PRAGMA table_info(user_settings)')}
            for name, declaration in {
                'scan_llm_group_id': 'INTEGER',
                'metadata_llm_group_id': 'INTEGER',
                'scan_use_llm': 'INTEGER NOT NULL DEFAULT 0',
                'scan_skip_existing': 'INTEGER NOT NULL DEFAULT 1',
                'scan_whitelist_only': 'INTEGER NOT NULL DEFAULT 0',
                'scan_llm_concurrency': 'INTEGER NOT NULL DEFAULT 0',
                'metadata_llm_concurrency': 'INTEGER NOT NULL DEFAULT 0',
            }.items():
                if name not in settings_columns:
                    conn.execute(f'ALTER TABLE user_settings ADD COLUMN {name} {declaration}')
            dataset_columns = {row['name'] for row in conn.execute('PRAGMA table_info(datasets)')}
            if 'name_source' not in dataset_columns:
                conn.execute("ALTER TABLE datasets ADD COLUMN name_source TEXT NOT NULL DEFAULT 'path'")
            if 'name_zh' not in dataset_columns:
                conn.execute("ALTER TABLE datasets ADD COLUMN name_zh TEXT NOT NULL DEFAULT ''")
            if 'metadata_details_json' not in dataset_columns:
                conn.execute("ALTER TABLE datasets ADD COLUMN metadata_details_json TEXT NOT NULL DEFAULT '{}'")
            if 'format_bytes_json' not in dataset_columns:
                conn.execute("ALTER TABLE datasets ADD COLUMN format_bytes_json TEXT NOT NULL DEFAULT '{}'")
            if 'directory_created_at' not in dataset_columns:
                conn.execute('ALTER TABLE datasets ADD COLUMN directory_created_at REAL')
            if 'directory_creation_checked_at' not in dataset_columns:
                conn.execute('ALTER TABLE datasets ADD COLUMN directory_creation_checked_at TEXT')
            snapshot_columns = {row['name'] for row in conn.execute('PRAGMA table_info(metadata_snapshots)')}
            if 'metadata_details_json' not in snapshot_columns:
                conn.execute("ALTER TABLE metadata_snapshots ADD COLUMN metadata_details_json TEXT NOT NULL DEFAULT '{}'")
            settings_columns = {row['name'] for row in conn.execute('PRAGMA table_info(user_settings)')}
            if 'propella_config_json' not in settings_columns:
                conn.execute("ALTER TABLE user_settings ADD COLUMN propella_config_json TEXT NOT NULL DEFAULT '{}'")
            conn.execute('''UPDATE user_settings
                SET propella_config_json=json_remove(propella_config_json,'$.scope','$.dataset_ids')
                WHERE json_valid(propella_config_json)
                  AND (json_type(propella_config_json,'$.scope') IS NOT NULL
                       OR json_type(propella_config_json,'$.dataset_ids') IS NOT NULL)''')
            if 'scan_llm_detect' not in settings_columns:
                conn.execute('ALTER TABLE user_settings ADD COLUMN scan_llm_detect INTEGER NOT NULL DEFAULT 0')
            migrated_metadata_paused = 'metadata_paused' not in settings_columns
            if migrated_metadata_paused:
                conn.execute('ALTER TABLE user_settings ADD COLUMN metadata_paused INTEGER NOT NULL DEFAULT 0')
            job_columns = {row['name'] for row in conn.execute('PRAGMA table_info(metadata_jobs)')}
            if 'workflow_id' not in job_columns:
                conn.execute('ALTER TABLE metadata_jobs ADD COLUMN workflow_id INTEGER')
            for workflow_table in ('quality_jobs', 'content_jobs'):
                columns = {row['name'] for row in conn.execute(f'PRAGMA table_info({workflow_table})')}
                if 'workflow_id' not in columns:
                    conn.execute(f'ALTER TABLE {workflow_table} ADD COLUMN workflow_id INTEGER')
            if 'batch_id' not in job_columns:
                conn.execute('ALTER TABLE metadata_jobs ADD COLUMN batch_id INTEGER')
            if 'llm_group_id' not in job_columns:
                conn.execute('ALTER TABLE metadata_jobs ADD COLUMN llm_group_id INTEGER')
            if 'cancel_requested' not in job_columns:
                conn.execute('ALTER TABLE metadata_jobs ADD COLUMN cancel_requested INTEGER NOT NULL DEFAULT 0')
            if 'cancel_group_id' not in job_columns:
                conn.execute('ALTER TABLE metadata_jobs ADD COLUMN cancel_group_id TEXT')
            if 'stop_action' not in job_columns:
                conn.execute('ALTER TABLE metadata_jobs ADD COLUMN stop_action TEXT')
            if 'llm_concurrency' not in job_columns:
                conn.execute('ALTER TABLE metadata_jobs ADD COLUMN llm_concurrency INTEGER NOT NULL DEFAULT 0')
            if 'retry_count' not in job_columns:
                conn.execute('ALTER TABLE metadata_jobs ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0')
            if 'started_at' not in job_columns:
                conn.execute('ALTER TABLE metadata_jobs ADD COLUMN started_at TEXT')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_metadata_jobs_running_since '
                         'ON metadata_jobs(status,started_at)')
            conn.execute("UPDATE metadata_jobs SET status='paused',stop_action='pause' WHERE status='cancelled' AND cancel_group_id IS NOT NULL")
            if migrated_metadata_paused:
                conn.execute("""UPDATE user_settings SET metadata_paused=1
                                WHERE metadata_paused=0 AND user_id IN
                                  (SELECT DISTINCT user_id FROM metadata_jobs WHERE status='paused')""")
            checkpoint_columns = {row['name'] for row in conn.execute('PRAGMA table_info(scan_checkpoints)')}
            if 'status' not in checkpoint_columns:
                conn.execute("ALTER TABLE scan_checkpoints ADD COLUMN status TEXT NOT NULL DEFAULT 'active'")
            whitelist_snapshot_columns = {
                row['name'] for row in conn.execute('PRAGMA table_info(whitelist_snapshots)')
            }
            if 'path_count' not in whitelist_snapshot_columns:
                conn.execute('ALTER TABLE whitelist_snapshots ADD COLUMN path_count INTEGER NOT NULL DEFAULT 0')
                conn.execute('''UPDATE whitelist_snapshots
                                SET path_count=CASE WHEN json_valid(paths_json)
                                    THEN json_array_length(paths_json) ELSE 0 END''')
            group_columns = {row['name'] for row in conn.execute('PRAGMA table_info(endpoint_groups)')}
            if 'disable_thinking' not in group_columns:
                conn.execute('ALTER TABLE endpoint_groups ADD COLUMN disable_thinking INTEGER NOT NULL DEFAULT 0')
            if 'system_type' not in group_columns:
                conn.execute("ALTER TABLE endpoint_groups ADD COLUMN system_type TEXT NOT NULL DEFAULT 'system2'")
            conn.execute("UPDATE endpoint_groups SET system_type='system2' "
                         "WHERE system_type IS NULL OR system_type NOT IN ('system1','system2')")
            conn.execute('CREATE INDEX IF NOT EXISTS idx_metadata_jobs_batch ON metadata_jobs(user_id,batch_id,status)')
            quality_job_columns = {row['name'] for row in conn.execute('PRAGMA table_info(quality_jobs)')}
            quality_batch_columns = {row['name'] for row in conn.execute('PRAGMA table_info(quality_batches)')}
            if 'auto_blacklist' not in quality_batch_columns:
                conn.execute('ALTER TABLE quality_batches ADD COLUMN auto_blacklist INTEGER NOT NULL DEFAULT 0')
            for name, declaration in {
                'cancel_requested': 'INTEGER NOT NULL DEFAULT 0',
                'stop_action': 'TEXT',
                'pause_group_id': 'TEXT',
                'llm_concurrency': 'INTEGER NOT NULL DEFAULT 1',
                'sampling_method': "TEXT NOT NULL DEFAULT 'file_prefix'",
                'priority': 'INTEGER NOT NULL DEFAULT 0',
            }.items():
                if name not in quality_job_columns:
                    conn.execute(f'ALTER TABLE quality_jobs ADD COLUMN {name} {declaration}')
            content_result_columns = {row['name'] for row in conn.execute('PRAGMA table_info(content_results)')}
            if 'profile_version' not in content_result_columns:
                conn.execute('ALTER TABLE content_results ADD COLUMN profile_version INTEGER NOT NULL DEFAULT 1')
            content_job_columns = {row['name'] for row in conn.execute('PRAGMA table_info(content_jobs)')}
            if 'batch_id' not in content_job_columns:
                conn.execute('ALTER TABLE content_jobs ADD COLUMN batch_id INTEGER')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_content_jobs_batch ON content_jobs(user_id,batch_id,status)')
            if 'task_concurrency' not in content_job_columns:
                conn.execute('ALTER TABLE content_jobs ADD COLUMN task_concurrency INTEGER NOT NULL DEFAULT 1')
            for name in ('skip_blacklist', 'auto_blacklist'):
                if name not in content_job_columns:
                    conn.execute(f'ALTER TABLE content_jobs ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0')
            if 'priority' not in content_job_columns:
                conn.execute('ALTER TABLE content_jobs ADD COLUMN priority INTEGER NOT NULL DEFAULT 0')
            automation_columns = {row['name'] for row in conn.execute('PRAGMA table_info(automation_settings)')}
            for name in ('scan_llm_concurrency', 'metadata_llm_concurrency'):
                if name not in automation_columns:
                    conn.execute(f'ALTER TABLE automation_settings ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0')
            conn.execute('''CREATE TABLE IF NOT EXISTS metadata_batches (
                id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                total INTEGER NOT NULL DEFAULT 0, remaining INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )''')
            batch_columns = {row['name'] for row in conn.execute('PRAGMA table_info(metadata_batches)')}
            if 'remaining' not in batch_columns:
                conn.execute('ALTER TABLE metadata_batches ADD COLUMN remaining INTEGER NOT NULL DEFAULT 0')
                conn.execute('''UPDATE metadata_batches SET remaining=(
                    SELECT COUNT(*) FROM metadata_jobs j WHERE j.batch_id=metadata_batches.id
                    AND j.user_id=metadata_batches.user_id
                    AND j.status IN ('pending','running','paused'))''')
            lineage_import_columns = {row['name'] for row in conn.execute('PRAGMA table_info(lineage_imports)')}
            for name, declaration in {
                'llm_group_id': 'INTEGER',
                'llm_model': "TEXT NOT NULL DEFAULT ''",
                'llm_status': "TEXT NOT NULL DEFAULT 'not_used'",
            }.items():
                if name not in lineage_import_columns:
                    conn.execute(f'ALTER TABLE lineage_imports ADD COLUMN {name} {declaration}')
            lineage_item_columns = {row['name'] for row in conn.execute('PRAGMA table_info(lineage_items)')}
            for name in ('parent_method', 'parent_reason', 'current_step', 'raw_rows_json'):
                if name not in lineage_item_columns:
                    default = "'[]'" if name == 'raw_rows_json' else "''"
                    conn.execute(f"ALTER TABLE lineage_items ADD COLUMN {name} TEXT NOT NULL DEFAULT {default}")
            if 'upstream_dataset_id' not in lineage_item_columns:
                conn.execute('ALTER TABLE lineage_items ADD COLUMN upstream_dataset_id INTEGER')
            if 'field_overrides_json' not in lineage_item_columns:
                conn.execute("ALTER TABLE lineage_items ADD COLUMN field_overrides_json TEXT NOT NULL DEFAULT '{}'")
            if 'node_origin' not in lineage_item_columns:
                conn.execute("ALTER TABLE lineage_items ADD COLUMN node_origin TEXT NOT NULL DEFAULT 'excel'")
            migrate_shared_catalog(conn)
            # This table was introduced after the shared-catalog migration on some
            # installations. Its old FK may still name the now-view `datasets`.
            blacklist_fk = [row['table'] for row in conn.execute(
                'PRAGMA foreign_key_list(quality_blacklist)') if row['from'] == 'dataset_id']
            if blacklist_fk == ['datasets']:
                conn.execute('''CREATE TABLE quality_blacklist_repaired (
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    dataset_id INTEGER NOT NULL REFERENCES catalog_datasets(id) ON DELETE CASCADE,
                    failure_count INTEGER NOT NULL, last_error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY(user_id,dataset_id))''')
                conn.execute('''INSERT INTO quality_blacklist_repaired
                    (user_id,dataset_id,failure_count,last_error,created_at)
                    SELECT b.user_id,b.dataset_id,b.failure_count,b.last_error,b.created_at
                    FROM quality_blacklist b JOIN catalog_datasets d ON d.id=b.dataset_id
                    JOIN users u ON u.id=b.user_id''')
                conn.execute('DROP TABLE quality_blacklist')
                conn.execute('ALTER TABLE quality_blacklist_repaired RENAME TO quality_blacklist')

    @staticmethod
    def _verify(conn: sqlite3.Connection, error: str) -> None:
        check = conn.execute('PRAGMA quick_check').fetchone()
        if not check or check[0] != 'ok':
            raise RuntimeError(error)

    def _prepare_snapshot_work_dir(self) -> None:
        """Hide old temporary files and bound interrupted snapshots to one group."""
        work_dir = self._snapshot_work_dir
        work_dir.mkdir(mode=0o700, exist_ok=True)
        if work_dir.stat().st_mode & 0o077:
            raise RuntimeError(f'快照临时目录必须仅当前用户可访问（权限 0700）：{work_dir}')
        pattern = re.compile(
            rf'^(\.{re.escape(self.snapshot_path.name)}\.\d+\.[0-9a-f]{{32}}\.tmp)(-wal|-shm)?$')
        moved = 0
        for candidate in self.snapshot_path.parent.iterdir():
            if not pattern.fullmatch(candidate.name) or not stat.S_ISREG(candidate.lstat().st_mode):
                continue
            candidate.rename(work_dir / candidate.name)
            moved += 1
        groups: dict[str, list[Path]] = {}
        for candidate in work_dir.iterdir():
            match = pattern.fullmatch(candidate.name)
            if match and stat.S_ISREG(candidate.lstat().st_mode):
                groups.setdefault(match[1], []).append(candidate)
        recoverable = [name for name, files in groups.items()
                       if any(candidate.name == name for candidate in files)]
        latest = max(recoverable, key=lambda name: (work_dir / name).stat().st_mtime_ns,
                     default=None)
        removed = 0
        for name, files in groups.items():
            if name == latest:
                continue
            for candidate in files:
                candidate.unlink()
                removed += 1
        if moved or removed:
            diagnostic_logger.info('整理 NFS 快照临时文件 moved=%s removed=%s retained=%s directory=%s',
                                   moved, removed, 1 if latest else 0, work_dir)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        top_level_checkout = False
        if self.local_path is not None:
            with self._sessions:
                if self._closing:
                    raise RuntimeError('数据库正在关闭，不能再执行新操作')
                self._active_sessions += 1
        try:
            if not self.in_memory:
                depth = getattr(self._checkout_depth, 'value', 0)
                if depth == 0:
                    waiting_since = time.monotonic()
                    if not self._checkout_slots.acquire(timeout=SQLITE_BUSY_TIMEOUT_SECONDS):
                        raise RuntimeError('SQLite 连接池等待超时；请检查长事务和并发任务数')
                    top_level_checkout = True
                    waited = time.monotonic() - waiting_since
                    if waited >= 0.5:
                        diagnostic_logger.warning('SQLite 连接池等待 %.2f 秒 thread=%s',
                                                  waited, threading.current_thread().name)
                self._checkout_depth.value = depth + 1
            with self._gate if self.in_memory else nullcontext():
                if self._closing:
                    raise RuntimeError('数据库正在关闭，不能再执行新操作')
                with self._connect_session() as conn:
                    yield conn
        finally:
            if not self.in_memory and getattr(self._checkout_depth, 'value', 0):
                self._checkout_depth.value -= 1
                if top_level_checkout:
                    self._checkout_slots.release()
            if self.local_path is not None:
                with self._sessions:
                    self._active_sessions -= 1
                    self._sessions.notify_all()

    @contextmanager
    def _connect_session(self) -> Iterator[sqlite3.Connection]:
        started = time.monotonic()
        pooled = not self.in_memory
        conn = None
        if pooled:
            try:
                conn = self._idle_connections.get_nowait()
            except Empty:
                pass
        if conn is None:
            conn = sqlite3.connect(self._memory_uri if self.in_memory else self.active_path,
                                   timeout=SQLITE_BUSY_TIMEOUT_SECONDS, uri=self.in_memory,
                                   check_same_thread=self.in_memory, factory=_DiagnosticConnection)
            try:
                conn.row_factory = sqlite3.Row
                conn.execute('PRAGMA foreign_keys=ON')
                conn.execute(f'PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_SECONDS * 1000}')
                if not self._journal_ready:
                    with self._journal_lock:
                        if not self._journal_ready:
                            conn.execute('PRAGMA journal_mode=WAL')
                            self._journal_ready = True
            except Exception:
                conn.close()
                raise
        setup_seconds = time.monotonic() - started
        if setup_seconds >= 0.5:
            diagnostic_logger.warning('SQLite 连接准备耗时 %.2f 秒 thread=%s',
                                      setup_seconds, threading.current_thread().name)
        in_use_since = time.monotonic()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            use_seconds = time.monotonic() - in_use_since
            if use_seconds >= 2:
                diagnostic_logger.warning('SQLite 会话耗时 %.2f 秒 thread=%s',
                                          use_seconds, threading.current_thread().name)
            if pooled and not self._closing:
                try:
                    self._idle_connections.put_nowait(conn)
                except Full:
                    conn.close()
            else:
                conn.close()

    def _close_idle_connections(self) -> None:
        while True:
            try:
                self._idle_connections.get_nowait().close()
            except Empty:
                return

    def snapshot(self, *, final: bool = False) -> None:
        """Persist a consistent image to the project directory (normally on NFS)."""
        if not self.in_memory and self.local_path is None:
            return
        with self._snapshot_lock:
            if self._closed or (self._closing and not final):
                return
            if self.local_path is not None:
                self._snapshot_local(final=final)
                return
            started = time.monotonic()
            image = sqlite3.connect(':memory:')
            try:
                with self._gate:
                    if final:
                        self._closing = True
                    assert self._keeper is not None
                    self._keeper.backup(image)
                temporary = self._snapshot_work_dir / (
                    f'.{self.snapshot_path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp')
                try:
                    target = sqlite3.connect(temporary)
                    try:
                        image.backup(target)
                        target.commit()
                        target.execute('PRAGMA journal_mode=DELETE')
                        check = target.execute('PRAGMA quick_check').fetchone()
                        if not check or check[0] != 'ok':
                            raise RuntimeError('新生成的数据库快照校验失败')
                    finally:
                        target.close()
                    fd = os.open(temporary, os.O_RDONLY)
                    try:
                        os.fsync(fd)
                    finally:
                        os.close(fd)
                    os.replace(temporary, self.snapshot_path)
                    try:
                        directory_fd = os.open(self.snapshot_path.parent, os.O_RDONLY)
                        try:
                            os.fsync(directory_fd)
                        finally:
                            os.close(directory_fd)
                    except OSError as exc:
                        diagnostic_logger.warning('NFS 快照目录同步失败：%s', exc)
                finally:
                    temporary.unlink(missing_ok=True)
                    Path(str(temporary) + '-wal').unlink(missing_ok=True)
                    Path(str(temporary) + '-shm').unlink(missing_ok=True)
                diagnostic_logger.info('内存数据库%s快照完成 path=%s elapsed=%.1fs bytes=%s',
                                       '最终' if final else '定时', self.snapshot_path,
                                       time.monotonic() - started, self.snapshot_path.stat().st_size)
                if final:
                    with self._gate:
                        self._keeper.close()
                        self._keeper = None
                        self._closed = True
                        if self._lock_fd is not None:
                            os.close(self._lock_fd)
                            self._lock_fd = None
            finally:
                image.close()

    def _snapshot_local(self, *, final: bool) -> None:
        assert self.local_path is not None
        started = time.monotonic()
        if final:
            with self._sessions:
                self._closing = True
                while self._active_sessions:
                    self._sessions.wait()
            self._close_idle_connections()
        local_image = self.local_path.with_name(f'.{self.local_path.name}.{uuid.uuid4().hex}.snapshot-tmp')
        remote_tmp = self._snapshot_work_dir / (
            f'.{self.snapshot_path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp')
        try:
            source = sqlite3.connect(f'file:{self.local_path}?mode=ro', uri=True,
                                     timeout=SQLITE_BUSY_TIMEOUT_SECONDS)
            try:
                target = sqlite3.connect(local_image)
                try:
                    source.backup(target)
                    target.commit()
                    mode = target.execute('PRAGMA journal_mode=DELETE').fetchone()
                    if not mode or mode[0].lower() != 'delete':
                        raise RuntimeError('无法将数据库快照切换为单文件 DELETE 日志模式')
                    self._verify(target, '新生成的本地数据库快照校验失败')
                finally:
                    target.close()
            finally:
                source.close()
            local_hash = hashlib.sha256()
            with local_image.open('rb') as input_file, remote_tmp.open('xb') as output_file:
                os.chmod(remote_tmp, 0o600)
                while chunk := input_file.read(1024 * 1024):
                    local_hash.update(chunk)
                    output_file.write(chunk)
                output_file.flush()
                os.fsync(output_file.fileno())
            remote_hash = hashlib.sha256()
            with remote_tmp.open('rb') as input_file:
                while chunk := input_file.read(1024 * 1024):
                    remote_hash.update(chunk)
            if remote_hash.digest() != local_hash.digest():
                raise RuntimeError('NFS 数据库快照复制后校验和不一致')
            os.replace(remote_tmp, self.snapshot_path)
            try:
                directory_fd = os.open(self.snapshot_path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            except OSError as exc:
                diagnostic_logger.warning('NFS 快照目录同步失败：%s', exc)
            diagnostic_logger.info('本地数据库%s快照完成 local=%s snapshot=%s elapsed=%.1fs bytes=%s',
                                   '最终' if final else '定时', self.local_path, self.snapshot_path,
                                   time.monotonic() - started, self.snapshot_path.stat().st_size)
            if final:
                self._closed = True
                if self._lock_fd is not None:
                    os.close(self._lock_fd)
                    self._lock_fd = None
        finally:
            local_image.unlink(missing_ok=True)
            Path(str(local_image) + '-wal').unlink(missing_ok=True)
            Path(str(local_image) + '-shm').unlink(missing_ok=True)
            remote_tmp.unlink(missing_ok=True)

    def one(self, sql: str, params: tuple = ()):
        with self.connect() as conn:
            return conn.execute(sql, params).fetchone()

    def all(self, sql: str, params: tuple = ()):
        with self.connect() as conn:
            return conn.execute(sql, params).fetchall()

    def start_read_replica(self, interval_seconds: int) -> None:
        if self.local_path is not None and self._read_replica is None:
            self._read_replica = ReadReplica(self.local_path, interval_seconds)

    def cached_all(self, sql: str, params: tuple = ()):
        """Use a fresh read copy when available; never serve a known stale copy."""
        replica = self._read_replica
        if replica is not None:
            with replica.connection() as conn:
                if conn is not None:
                    started = time.monotonic()
                    try:
                        rows = conn.execute(sql, params).fetchall()
                    except Exception:
                        _sql_diagnostics.record(sql, 'cached_read', time.monotonic() - started,
                                                failed=True)
                        raise
                    _sql_diagnostics.record(sql, 'cached_read', time.monotonic() - started)
                    return rows
        return self.all(sql, params)

    def cached_one(self, sql: str, params: tuple = ()):
        replica = self._read_replica
        if replica is not None:
            with replica.connection() as conn:
                if conn is not None:
                    started = time.monotonic()
                    try:
                        row = conn.execute(sql, params).fetchone()
                    except Exception:
                        _sql_diagnostics.record(sql, 'cached_read', time.monotonic() - started,
                                                failed=True)
                        raise
                    _sql_diagnostics.record(sql, 'cached_read', time.monotonic() - started)
                    return row
        return self.one(sql, params)

    @contextmanager
    def cached_connect(self) -> Iterator[sqlite3.Connection]:
        replica = self._read_replica
        if replica is not None:
            with replica.connection() as conn:
                if conn is not None:
                    yield conn
                    return
        with self.connect() as conn:
            yield conn

    def close_read_replica(self) -> None:
        if self._read_replica is not None:
            self._read_replica.close()
            self._read_replica = None
