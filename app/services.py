from __future__ import annotations

import hmac
import json
import io
import os
import re
import shutil
import sqlite3
import threading
import time
import traceback
import uuid
import zipfile
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from .config import Config, validate_dataset_root
from .database import Database
from .directory_times import directory_creation_time
from .diagnostics import logger as diagnostic_logger
from .scanner import ScanCancelled, is_under, scan_root
from .scan_assist import screen_candidates, score_dataset_directories
from .security import hash_password, verify_password
from .llm_groups import (group_completion, group_parallelism,
                         parse_endpoints, request_completion)
from .llm_parallel import completed_batches
from .dataset_chat import ask_dataset_assistant
from .lineage import (MAX_WORKBOOK_BYTES, import_lineage_workbook, lineage_items, lineage_tree_items,
                      rematch_lineage, set_lineage_links, save_lineage_node,
                      create_lineage_node, delete_lineage_node)


def _progress_percent(done: int, total: int) -> str:
    return f'{100 * done / total:.1f}%' if total else '100.0%'


QUALITY_BLACKLIST_FAILURE_THRESHOLD = 3


def _cached_cancel_check(read_state, interval_seconds: float = 0.5):
    """Avoid a SQLite SELECT for every sampled record while retaining prompt stops."""
    last_checked = 0.0
    stopped = False

    def check() -> bool:
        nonlocal last_checked, stopped
        if stopped:
            return True
        now = time.monotonic()
        if now - last_checked >= interval_seconds:
            stopped = bool(read_state())
            last_checked = now
        return stopped

    return check


class PlatformService:
    def __init__(self, db: Database, config: Config):
        for root in config.initial_roots:
            validate_dataset_root(config, root)
        self.db = db
        self.config = config
        self._scan_lock = threading.Lock()
        self._job_lock = threading.Lock()
        self._metadata_executor = ThreadPoolExecutor(max_workers=config.max_llm_concurrency,
                                                     thread_name_prefix='metadata-llm')
        self._metadata_active: dict[Future, tuple[int, int | None, int | None, int, int]] = {}
        self._quality_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='quality-job')
        self._quality_active: Future | None = None
        self._quality_job_id: int | None = None
        self._content_executor = ThreadPoolExecutor(max_workers=config.max_llm_concurrency,
                                                    thread_name_prefix='content-job')
        self._content_active: dict[Future, int] = {}
        self._scan_progress: dict[int, dict] = {}
        self._scan_cancel: dict[int, threading.Event] = {}
        self._scan_action: dict[int, str | None] = {}
        self._scan_progress_lock = threading.Lock()
        self._seed_initial_endpoint_groups()

    def _seed_initial_endpoint_groups(self, user_id: int | None = None) -> None:
        if not self.config.initial_endpoint_groups:
            return
        with self.db.connect() as conn:
            user_ids = [user_id] if user_id is not None else [
                row['id'] for row in conn.execute('SELECT id FROM users')]
            for current_user_id in user_ids:
                self._seed_initial_endpoint_groups_for_user(conn, current_user_id)

    def _seed_initial_endpoint_groups_for_user(self, conn: sqlite3.Connection, user_id: int) -> None:
        for preset in self.config.initial_endpoint_groups:
            applied = conn.execute('''INSERT OR IGNORE INTO endpoint_group_presets_applied(user_id,preset_name)
                                      VALUES(?,?)''', (user_id, preset.name))
            if not applied.rowcount:
                continue
            conn.execute('''INSERT OR IGNORE INTO endpoint_groups(
                            user_id,name,model,api_key,endpoints_json,disable_thinking,system_type)
                            VALUES(?,?,?,?,?,?,?)''',
                         (user_id, preset.name, preset.model, preset.api_key,
                          json.dumps(preset.endpoints, ensure_ascii=False), int(preset.disable_thinking),
                          preset.system_type))

    def register(self, username: str, password: str) -> int:
        if self.config.login_only:
            raise ValueError('当前平台已关闭自助注册，请使用已有账号登录')
        username = self._validated_username(username)
        password_hash = hash_password(password)
        with self.db.connect() as conn:
            try:
                cursor = conn.execute('INSERT INTO users(username,password_hash) VALUES(?,?)', (username, password_hash))
            except sqlite3.IntegrityError as exc:
                raise ValueError('用户名已存在') from exc
            user_id = cursor.lastrowid
            conn.execute('INSERT INTO user_settings(user_id,scan_interval_seconds) VALUES(?,?)',
                         (user_id, self.config.scan_interval_seconds))
            # In managed deployments new accounts start without dataset access.
            # Existing accounts receive their previous roots during migration.
            if not self.config.management_password:
                for root in self.config.initial_roots:
                    conn.execute('INSERT OR IGNORE INTO roots(user_id,path) VALUES(?,?)',
                                 (user_id, str(Path(root).resolve())))
                    conn.execute('INSERT OR IGNORE INTO user_root_permissions(user_id,path) VALUES(?,?)',
                                 (user_id, str(Path(root).resolve())))
            self._seed_initial_endpoint_groups_for_user(conn, user_id)
        (self.config.artifacts / str(user_id)).mkdir(parents=True, exist_ok=True)
        return user_id

    def login(self, username: str, password: str) -> int | None:
        user = self.db.one('SELECT id,password_hash FROM users WHERE username=?', (username.strip().lower(),))
        return user['id'] if user and verify_password(password, user['password_hash']) else None

    def verify_management_password(self, password: str) -> bool:
        expected = self.config.management_password
        return bool(expected) and hmac.compare_digest(str(password or ''), expected)

    def _require_catalog_write(self, management_access: bool) -> None:
        if self.config.management_password and not management_access:
            raise PermissionError('仅使用管理密码登录的管理员可修改共享数据集及识别结果')

    @staticmethod
    def _validated_username(username: str) -> str:
        username = str(username or '').strip().lower()
        if not re.fullmatch(r'(?!.*\.\.)[a-z0-9_](?:[a-z0-9_.]{1,30}[a-z0-9_])?', username):
            raise ValueError('用户名需为 3–32 位小写字母、数字、下划线或英文句点；句点不能在首尾或连续出现')
        return username

    def _require_management_session(self, requester_id: int, auth_version: int,
                                    management_access: bool) -> None:
        if not management_access or not self.config.management_password:
            raise PermissionError('仅使用管理密码登录的用户可管理账号')
        requester = self.db.one('SELECT auth_version FROM users WHERE id=?', (requester_id,))
        if not requester or requester['auth_version'] != auth_version:
            raise PermissionError('管理员会话已失效，请重新登录')

    def managed_users(self, requester_id: int, auth_version: int, *,
                      management_access: bool = False, query: str = '',
                      page: int = 1, page_size: int = 20) -> dict:
        """Return account status, never password hashes or plaintext credentials."""
        self._require_management_session(requester_id, auth_version, management_access)
        page = max(1, int(page))
        page_size = max(1, min(100, int(page_size)))
        pattern = '%' + str(query or '').strip().lower() + '%'
        total = self.db.one('SELECT COUNT(*) AS n FROM users WHERE username LIKE ?', (pattern,))['n']
        pages = max(1, (total + page_size - 1) // page_size)
        page = min(page, pages)
        rows = self.db.all('''SELECT u.id,u.username,u.created_at,u.password_updated_at,
                CASE WHEN u.password_hash!='' THEN 1 ELSE 0 END AS password_set,
                (SELECT COUNT(*) FROM datasets d WHERE d.user_id=u.id AND d.status='active')
                    AS dataset_count,
                (SELECT COUNT(*) FROM user_root_permissions p WHERE p.user_id=u.id)
                    AS root_count
            FROM users u WHERE u.username LIKE ? ORDER BY u.id
            LIMIT ? OFFSET ?''', (pattern, page_size, (page - 1) * page_size))
        return {'users': [dict(row) for row in rows], 'total': total,
                'page': page, 'pages': pages}

    def update_managed_user(self, requester_id: int, auth_version: int, target_id: int,
                            *, username: str, password: str = '',
                            management_access: bool = False) -> dict:
        """Change login credentials without moving user-owned data or exposing hashes."""
        self._require_management_session(requester_id, auth_version, management_access)
        normalized = self._validated_username(username)
        new_hash = hash_password(password) if password else None
        with self.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            target = conn.execute('SELECT id,username,auth_version FROM users WHERE id=?',
                                  (target_id,)).fetchone()
            if not target:
                raise ValueError('用户不存在，请刷新列表')
            if normalized == target['username'] and new_hash is None:
                raise ValueError('用户名和密码均未修改')
            assignments = ['username=?', 'auth_version=auth_version+1']
            values: list = [normalized]
            if new_hash is not None:
                assignments += ['password_hash=?', 'password_updated_at=CURRENT_TIMESTAMP']
                values.append(new_hash)
            try:
                conn.execute(f'UPDATE users SET {", ".join(assignments)} WHERE id=?',
                             (*values, target_id))
            except sqlite3.IntegrityError as exc:
                raise ValueError('用户名已存在') from exc
            new_version = target['auth_version'] + 1
        diagnostic_logger.info('管理员修改账号 requester=%s target=%s username_changed=%s '
                               'password_changed=%s', requester_id, target_id,
                               normalized != target['username'], new_hash is not None)
        return {'id': target_id, 'username': normalized,
                'auth_version': new_version, 'password_changed': new_hash is not None}

    def roots(self, user_id: int):
        permissions = self.allowed_root_paths(user_id)
        return [dict(row) for row in self.db.all('SELECT * FROM roots WHERE user_id=? ORDER BY id',
                                                 (user_id,))
                if any(is_under(Path(row['path']), Path(allowed)) for allowed in permissions)]

    def allowed_root_paths(self, user_id: int) -> list[str]:
        return [row['path'] for row in self.db.all(
            'SELECT path FROM user_root_permissions WHERE user_id=? ORDER BY path', (user_id,))]

    def managed_root_permissions(self, requester_id: int, auth_version: int,
                                 target_id: int, *, management_access: bool = False) -> list[str]:
        self._require_management_session(requester_id, auth_version, management_access)
        if not self.db.one('SELECT 1 FROM users WHERE id=?', (target_id,)):
            raise ValueError('用户不存在')
        return self.allowed_root_paths(target_id)

    def set_managed_root_permissions(self, requester_id: int, auth_version: int,
                                     target_id: int, paths: list[str], *,
                                     management_access: bool = False) -> list[str]:
        self._require_management_session(requester_id, auth_version, management_access)
        if not isinstance(paths, list):
            raise ValueError('根路径权限必须是列表')
        normalized = set()
        for raw in paths:
            path = Path(str(raw)).expanduser().resolve()
            if not path.is_dir():
                raise ValueError(f'根路径不存在或无法访问：{path}')
            validate_dataset_root(self.config, path)
            normalized.add(str(path))
        with self.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            if not conn.execute('SELECT 1 FROM users WHERE id=?', (target_id,)).fetchone():
                raise ValueError('用户不存在')
            conn.execute('DELETE FROM user_root_permissions WHERE user_id=?', (target_id,))
            conn.executemany('INSERT INTO user_root_permissions(user_id,path) VALUES(?,?)',
                             [(target_id, path) for path in sorted(normalized)])
            conn.executemany('''INSERT INTO roots(user_id,path) VALUES(?,?)
                ON CONFLICT(user_id,path) DO UPDATE SET enabled=1''',
                             [(target_id, path) for path in sorted(normalized)])
            for row in conn.execute('SELECT id,path FROM roots WHERE user_id=? AND enabled=1',
                                    (target_id,)):
                if not any(is_under(Path(row['path']), Path(path)) for path in normalized):
                    conn.execute('UPDATE roots SET enabled=0 WHERE id=?', (row['id'],))
        diagnostic_logger.info('管理员调整根路径权限 requester=%s target=%s root_count=%s',
                               requester_id, target_id, len(normalized))
        return sorted(normalized)

    def add_root(self, user_id: int, path: str):
        resolved = Path(path).expanduser().resolve()
        if not resolved.is_dir():
            raise ValueError('目录不存在或无法访问')
        validate_dataset_root(self.config, resolved)
        if not any(is_under(resolved, Path(allowed)) for allowed in self.allowed_root_paths(user_id)):
            raise PermissionError('没有此根路径的访问权限，请联系管理员授权')
        with self.db.connect() as conn:
            conn.execute('INSERT OR IGNORE INTO roots(user_id,path) VALUES(?,?)', (user_id, str(resolved)))

    def set_root_enabled(self, user_id: int, root_id: int, enabled: bool):
        with self.db.connect() as conn:
            if not conn.execute('SELECT 1 FROM roots WHERE id=? AND user_id=?', (root_id, user_id)).fetchone():
                raise ValueError('数据根目录不存在')
            conn.execute('UPDATE roots SET enabled=? WHERE id=? AND user_id=?',
                         (int(enabled), root_id, user_id))

    def update_root(self, user_id: int, root_id: int, path: str):
        resolved = Path(path).expanduser().resolve()
        if not resolved.is_dir():
            raise ValueError('目录不存在或无法访问')
        validate_dataset_root(self.config, resolved)
        if not any(is_under(resolved, Path(allowed)) for allowed in self.allowed_root_paths(user_id)):
            raise PermissionError('没有此根路径的访问权限，请联系管理员授权')
        with self.db.connect() as conn:
            row = conn.execute('SELECT path FROM roots WHERE id=? AND user_id=?',
                               (root_id, user_id)).fetchone()
            if not row:
                raise ValueError('数据根目录不存在')
            if row['path'] == str(resolved):
                return
            if conn.execute('SELECT 1 FROM roots WHERE user_id=? AND path=?',
                            (user_id, str(resolved))).fetchone():
                raise ValueError('该根目录已存在')
            conn.execute('UPDATE roots SET path=?,last_scan_at=NULL,last_scan_error=NULL WHERE id=? AND user_id=?',
                         (str(resolved), root_id, user_id))

    def resolve_user_path(self, user_id: int, path: str, include_blocked: bool = False) -> Path:
        resolved = Path(path).expanduser().resolve()
        if not any(is_under(resolved, Path(allowed)) for allowed in self.allowed_root_paths(user_id)):
            raise PermissionError('没有此路径的访问权限，请联系管理员授权')
        if not any(is_under(resolved, Path(root['path'])) for root in self.roots(user_id)):
            raise PermissionError('路径不在当前账号的任何数据根目录内，请先添加对应根路径')
        if not include_blocked and any(is_under(resolved, Path(row['path'])) for row in self.rules(user_id) if row['kind'] == 'deny'):
            raise PermissionError('路径被黑名单排除')
        return resolved

    def add_rule(self, user_id: int, path: str, kind: str):
        if kind not in {'allow', 'deny'}:
            raise ValueError('规则类型无效')
        resolved = self.resolve_user_path(user_id, path, include_blocked=True)
        if kind == 'allow' and not any(
                root['enabled'] and is_under(resolved, Path(root['path']))
                for root in self.roots(user_id)):
            raise PermissionError('白名单路径不在任何已启用的数据根目录内，请添加并启用对应根路径')
        if kind == 'allow' and not resolved.is_dir():
            raise ValueError('白名单目录不存在')
        with self.db.connect() as conn:
            conn.execute('INSERT OR IGNORE INTO path_rules(user_id,path,kind) VALUES(?,?,?)', (user_id, str(resolved), kind))

    def unregister_and_blacklist(self, user_id: int, dataset_ids: list[int], *,
                                 management_access: bool = False) -> dict:
        """Atomically hide registrations and block their paths; never modify source files."""
        self._require_catalog_write(management_access)
        chosen_ids = {int(dataset_id) for dataset_id in dataset_ids}
        if not chosen_ids:
            raise ValueError('请先选择数据集')
        stale_assets: list[Path] = []
        with self.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            rows = [dict(row) for row in conn.execute(
                'SELECT id,path FROM datasets WHERE user_id=?', (user_id,))]
            chosen = [row for row in rows if row['id'] in chosen_ids]
            if len(chosen) != len(chosen_ids):
                raise ValueError('部分数据集不存在或无权访问，请刷新页面后重试')
            blocked_paths = [Path(row['path']) for row in chosen]
            removed = [row for row in rows if any(is_under(Path(row['path']), path)
                                                     for path in blocked_paths)]
            for row in removed:
                for table, description in (('metadata_jobs', '元数据'),
                                           ('quality_jobs', '质量识别'),
                                           ('content_jobs', '内容识别')):
                    active = conn.execute(f'''SELECT 1 FROM {table}
                        WHERE dataset_id=? AND status IN ('pending','running','paused') LIMIT 1''',
                        (row['id'],)).fetchone()
                    if active:
                        raise ValueError(f"{row['path']} 仍有未结束的{description}任务，请先暂停或终止任务")
            for path in blocked_paths:
                conn.execute('INSERT OR IGNORE INTO path_rules(user_id,path,kind) VALUES(?,?,?)',
                             (user_id, str(path), 'deny'))
            for row in sorted(removed, key=lambda item: len(Path(item['path']).parts), reverse=True):
                stale_assets.extend(Path(item['asset_path']) for item in conn.execute(
                    'SELECT asset_path FROM catalog_quality_results WHERE dataset_id=? AND asset_path IS NOT NULL',
                    (row['id'],)))
                conn.execute("DELETE FROM group_items WHERE path=? AND item_kind='dataset'",
                             (row['path'],))
                conn.execute('DELETE FROM datasets WHERE id=? AND user_id=?', (row['id'], user_id))
        for asset in stale_assets:
            if is_under(asset.resolve(), self.config.artifacts.resolve()):
                try:
                    asset.unlink(missing_ok=True)
                except OSError as exc:
                    diagnostic_logger.warning('清理已删除数据集的质量资产失败：%s: %s', asset, exc)
        return {'selected': len(chosen), 'unregistered': len(removed)}

    def delete_registered_subtree(self, user_id: int, dataset_id: int, *,
                                  management_access: bool = False) -> dict:
        """Remove one registered subtree, its results and owned assets; keep source files."""
        if not management_access or not self.config.management_password:
            raise PermissionError('仅使用管理密码登录的用户可删除注册数据集')
        rows = [dict(row) for row in self.db.all(
            'SELECT id,path FROM datasets WHERE user_id=?', (user_id,))]
        target = next((row for row in rows if row['id'] == dataset_id), None)
        if target is None:
            raise ValueError('数据集不存在或无权访问，请刷新页面后重试')
        removed_ids = [row['id'] for row in rows
                       if is_under(Path(row['path']), Path(target['path']))]
        report = self.unregister_and_blacklist(user_id, [dataset_id], management_access=True)
        asset_root = self.config.artifacts / str(user_id) / 'quality' / 'propella'
        cleanup_errors = []
        for removed_id in removed_ids:
            asset_dir = asset_root / f'dataset-{removed_id}'
            try:
                if asset_dir.is_symlink():
                    asset_dir.unlink()
                elif asset_dir.is_dir():
                    shutil.rmtree(asset_dir)
            except OSError as exc:
                cleanup_errors.append(f'{asset_dir}: {exc}')
                diagnostic_logger.warning('删除注册数据集后清理标注资产失败：%s: %s', asset_dir, exc)
        report['asset_cleanup_errors'] = cleanup_errors
        return report

    def confirm_scan_registrations(self, user_id: int, selected_ids: list[int],
                                   listed_ids: list[int] | None = None, *,
                                   management_access: bool = False) -> dict:
        """Keep the selected registration forest and blacklist each unselected subtree root."""
        self._require_catalog_write(management_access)
        if self.scan_status(user_id).get('phase') in {
                'scanning', 'screening', 'naming', 'pausing', 'terminating'}:
            raise ValueError('路径扫描仍在运行，请等待扫描结束后再确认注册列表')
        selected = {int(dataset_id) for dataset_id in selected_ids}
        rows = [dict(row) for row in self.db.all(
            "SELECT id,parent_id FROM datasets WHERE user_id=? AND status='active'", (user_id,))]
        known = {row['id'] for row in rows}
        listed = known if listed_ids is None else {int(dataset_id) for dataset_id in listed_ids}
        if listed != known:
            raise ValueError('注册列表已变化，请重新打开列表后确认')
        if not selected <= known:
            raise ValueError('注册列表已变化，请刷新后重新确认')
        by_id = {row['id']: row for row in rows}
        for dataset_id in selected:
            parent_id = by_id[dataset_id]['parent_id']
            if parent_id in known and parent_id not in selected:
                raise ValueError('保留子数据集时必须同时保留它的父数据集')
        removed = known - selected
        subtree_roots = sorted(dataset_id for dataset_id in removed
                               if by_id[dataset_id]['parent_id'] not in removed)
        if not subtree_roots:
            return {'selected': len(selected), 'unregistered': 0, 'blacklisted': 0}
        report = self.unregister_and_blacklist(user_id, subtree_roots,
                                               management_access=management_access)
        return {'selected': len(selected), 'unregistered': report['unregistered'],
                'blacklisted': report['selected']}

    def remove_rule(self, user_id: int, rule_id: int):
        with self.db.connect() as conn:
            conn.execute('DELETE FROM path_rules WHERE id=? AND user_id=?', (rule_id, user_id))

    def update_rule(self, user_id: int, rule_id: int, path: str):
        row = self.db.one('SELECT kind FROM path_rules WHERE id=? AND user_id=?', (rule_id, user_id))
        if not row:
            raise ValueError('规则不存在')
        resolved = self.resolve_user_path(user_id, path, include_blocked=True)
        if not resolved.is_dir():
            raise ValueError('规则目录不存在')
        with self.db.connect() as conn:
            conn.execute('UPDATE path_rules SET path=? WHERE id=? AND user_id=?',
                         (str(resolved), rule_id, user_id))

    def rules(self, user_id: int):
        return [dict(row) for row in self.db.all('SELECT * FROM path_rules WHERE user_id=? ORDER BY kind,path', (user_id,))]

    def save_whitelist_snapshot(self, user_id: int, name: str) -> int:
        name = name.strip()[:120]
        if not name:
            raise ValueError('请填写白名单快照名称')
        paths = sorted(row['path'] for row in self.rules(user_id) if row['kind'] == 'allow')
        with self.db.connect() as conn:
            cursor = conn.execute('''INSERT INTO whitelist_snapshots(user_id,name,paths_json,path_count)
                                     VALUES(?,?,?,?)''',
                                  (user_id, name, json.dumps(paths, ensure_ascii=False), len(paths)))
            return cursor.lastrowid

    def whitelist_snapshots(self, user_id: int, before_id: int | None = None,
                            limit: int = 30) -> list[dict]:
        rows = self.db.all('''SELECT id,name,path_count,created_at FROM whitelist_snapshots
                              WHERE user_id=? AND (? IS NULL OR id<?)
                              ORDER BY id DESC LIMIT ?''',
                           (user_id, before_id, before_id, min(limit, 100)))
        return [dict(row) for row in rows]

    def whitelist_snapshot_detail(self, user_id: int, snapshot_id: int) -> dict:
        row = self.db.one('''SELECT id,name,paths_json,path_count,created_at
                             FROM whitelist_snapshots WHERE id=? AND user_id=?''',
                          (snapshot_id, user_id))
        if not row:
            raise ValueError('白名单快照不存在或无权访问')
        return {**dict(row), 'paths': json.loads(row['paths_json'])}

    def load_whitelist_snapshot(self, user_id: int, snapshot_id: int) -> dict:
        if self.scan_status(user_id).get('phase') in {
                'scanning', 'screening', 'naming', 'pausing', 'terminating'}:
            raise ValueError('路径扫描正在运行，请等待结束后再加载白名单快照')
        snapshot = self.whitelist_snapshot_detail(user_id, snapshot_id)
        paths = snapshot['paths']
        roots = [Path(item['path']) for item in self.roots(user_id) if item['enabled']]
        invalid = [path for path in paths if not Path(path).is_dir()
                   or not any(is_under(Path(path), root) for root in roots)]
        if invalid:
            raise ValueError(f'快照包含不存在或不属于已启用根目录的路径；'
                             f'请添加并启用对应的数据根目录：{invalid[:5]}')
        with self.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute("DELETE FROM path_rules WHERE user_id=? AND kind='allow'", (user_id,))
            conn.executemany('''INSERT INTO path_rules(user_id,path,kind) VALUES(?,?,'allow')''',
                             [(user_id, path) for path in paths])
        return {'name': snapshot['name'], 'count': len(paths)}

    def settings(self, user_id: int) -> dict:
        return dict(self.db.one('SELECT * FROM user_settings WHERE user_id=?', (user_id,)))

    def propella_recognition_config(self, user_id: int) -> dict:
        row = self.db.one('SELECT propella_config_json FROM user_settings WHERE user_id=?',
                          (user_id,))
        if not row:
            raise ValueError('用户不存在')
        try:
            saved = json.loads(row['propella_config_json'] or '{}')
        except (TypeError, ValueError):
            return {}
        if not isinstance(saved, dict):
            return {}
        # Older saved forms included a one-off dataset selection. Never restore it.
        defaults = {'group_id', 'concurrency', 'sample_limit',
                    'sampling_method', 'skip_recognized', 'skip_blacklist', 'auto_blacklist'}
        return {key: value for key, value in saved.items() if key in defaults}

    def save_propella_recognition_config(self, user_id: int, *, group_id: int,
                                         concurrency: int | float, sample_limit: int,
                                         sampling_method: str, skip_recognized: bool,
                                         skip_blacklist: bool = True,
                                         auto_blacklist: bool = False) -> dict:
        from .propella_quality import PROPELLA_SAMPLING_METHODS

        if not any(group['id'] == group_id for group in self.endpoint_groups(user_id)):
            raise ValueError('质量识别 Endpoint Group 不存在')
        if concurrency is None:
            raise ValueError('请设置质量识别 Endpoint 请求并发度')
        llm_concurrency = self._validated_llm_concurrency(user_id, group_id, concurrency)
        if llm_concurrency < 1:
            raise ValueError('质量识别 Endpoint 请求并发度至少为 1')
        sample_limit = int(sample_limit)
        if sample_limit < 1:
            raise ValueError('每个数据集抽样条数至少为 1')
        if sampling_method not in PROPELLA_SAMPLING_METHODS:
            raise ValueError(f'不支持的质量识别抽样方法：{sampling_method}')
        config = {
            'group_id': group_id, 'concurrency': llm_concurrency,
            'sample_limit': sample_limit, 'sampling_method': sampling_method,
            'skip_recognized': bool(skip_recognized),
            'skip_blacklist': bool(skip_blacklist),
            'auto_blacklist': bool(auto_blacklist),
        }
        with self.db.connect() as conn:
            updated = conn.execute('''UPDATE user_settings SET propella_config_json=?
                WHERE user_id=?''', (json.dumps(config, ensure_ascii=False), user_id)).rowcount
        if not updated:
            raise ValueError('用户不存在')
        return config

    def quality_blacklist_preview(self, user_id: int, *, limit: int = 100) -> dict:
        total = self.db.one('SELECT COUNT(*) AS n FROM quality_blacklist WHERE user_id=?',
                            (user_id,))['n']
        rows = self.db.all('''SELECT b.dataset_id,b.failure_count,b.last_error,b.created_at,
                d.name,d.path FROM quality_blacklist b
                JOIN datasets d ON d.id=b.dataset_id AND d.user_id=b.user_id
                WHERE b.user_id=? ORDER BY b.created_at DESC,b.dataset_id DESC LIMIT ?''',
                (user_id, max(1, min(int(limit), 100))))
        return {'total': total, 'items': [dict(row) for row in rows]}

    def remove_quality_blacklist(self, user_id: int, dataset_id: int) -> bool:
        with self.db.connect() as conn:
            return bool(conn.execute('''DELETE FROM quality_blacklist
                WHERE user_id=? AND dataset_id=?''', (user_id, dataset_id)).rowcount)

    def save_settings(self, user_id: int, endpoint: str, model: str, api_key: str,
                      scan_enabled: bool, interval_seconds: int, auto_metadata: bool, metadata_mode: str):
        if metadata_mode not in {'missing', 'full'}:
            raise ValueError('元信息刷新模式无效')
        if endpoint and not endpoint.startswith(('http://', 'https://')):
            raise ValueError('vLLM endpoint 需以 http:// 或 https:// 开头')
        with self.db.connect() as conn:
            conn.execute('''UPDATE user_settings SET vllm_endpoint=?,vllm_model=?,vllm_api_key=?,
                            scan_enabled=?,scan_interval_seconds=?,auto_metadata=?,metadata_mode=?
                            WHERE user_id=?''', (endpoint.rstrip('/'), model.strip(), api_key,
                            int(scan_enabled), max(60, int(interval_seconds)), int(auto_metadata), metadata_mode, user_id))

    def endpoint_groups(self, user_id: int) -> list[dict]:
        groups = [dict(row) for row in self.db.all(
            'SELECT * FROM endpoint_groups WHERE user_id=? ORDER BY name', (user_id,))]
        for group in groups:
            group['endpoints'] = json.loads(group['endpoints_json'])
        return groups

    def available_llm_concurrency(self, user_id: int, group_id: int | None) -> int:
        return group_parallelism(self.db, user_id, group_id, self.config.max_llm_concurrency)

    def _validated_llm_concurrency(self, user_id: int, group_id: int | None,
                                   value: int | float | None) -> int:
        if value is None:
            return 0  # Existing configuration: use all currently available endpoints.
        try:
            requested = int(value)
            if isinstance(value, bool) or requested != float(value) or requested < 0:
                raise ValueError
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError('并发数必须是非负整数') from exc
        available = self.available_llm_concurrency(user_id, group_id)
        if requested > available:
            raise ValueError(f'并发数不能超过可用最大并发数 {available}')
        return requested

    def chat_about_datasets(self, user_id: int, group_id: int, question: str,
                            history: list[dict], current_dataset_id: int | None = None) -> str:
        if not any(group['id'] == group_id for group in self.endpoint_groups(user_id)):
            raise ValueError('Endpoint Group 不存在')
        return ask_dataset_assistant(self.db, self.config, user_id, group_id, question,
                                     history, current_dataset_id)

    def import_lineage(self, user_id: int, filename: str, raw: bytes,
                       group_id: int | None = None, progress=None) -> dict:
        if group_id is not None and not any(
                group['id'] == group_id for group in self.endpoint_groups(user_id)):
            raise ValueError('血缘识别 Endpoint Group 不存在')
        return import_lineage_workbook(self.db, self.config, user_id, filename, raw,
                                       group_id, progress)

    def lineage_import_directory(self) -> Path:
        directory = (self.config.project_dir / 'data' / 'lineage_imports').resolve()
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def import_lineage_server_file(self, user_id: int, path: str,
                                   group_id: int | None = None, progress=None) -> dict:
        """Import an xlsx already placed in the dedicated server-side inbox."""
        root = self.lineage_import_directory()
        value = str(path or '').strip()
        if not value:
            raise ValueError('请填写服务器 Excel 文件路径')
        candidate = Path(value).expanduser()
        if not candidate.is_absolute():
            candidate = root / candidate
        try:
            resolved = candidate.resolve(strict=True)
        except (FileNotFoundError, OSError) as exc:
            raise ValueError('服务器 Excel 文件不存在或无法读取') from exc
        if root != resolved.parent and root not in resolved.parents:
            raise PermissionError(f'只允许导入目录内的文件：{root}')
        if not resolved.is_file() or resolved.suffix.casefold() != '.xlsx':
            raise ValueError('服务器文件必须是 .xlsx 文件')
        size = resolved.stat().st_size
        if size > MAX_WORKBOOK_BYTES:
            raise ValueError('血缘 Excel 不能超过 30 MB')
        raw = resolved.read_bytes()
        return self.import_lineage(user_id, resolved.name, raw, group_id, progress)

    def lineage_items(self, user_id: int, import_id: int | None = None) -> list[dict]:
        return lineage_items(self.db, user_id, import_id)

    def lineage_tree_items(self, user_id: int, import_id: int | None = None) -> list[dict]:
        return lineage_tree_items(self.db, user_id, import_id)

    def save_lineage_node(self, user_id: int, item_id: int, fields: dict[str, str]) -> None:
        save_lineage_node(self.db, user_id, item_id, fields)

    def create_lineage_node(self, user_id: int, anchor_id: int,
                            relation: str, fields: dict[str, str]) -> int:
        return create_lineage_node(self.db, user_id, anchor_id, relation, fields)

    def delete_lineage_node(self, user_id: int, item_id: int) -> None:
        delete_lineage_node(self.db, user_id, item_id)

    def rematch_lineage(self, user_id: int, import_id: int | None = None) -> dict:
        return rematch_lineage(self.db, user_id, import_id)

    def set_lineage_links(self, user_id: int, item_id: int,
                          dataset_id: int | None, parent_item_id: int | None,
                          upstream_dataset_id: int | None = None) -> None:
        set_lineage_links(self.db, user_id, item_id, dataset_id, parent_item_id,
                          upstream_dataset_id)

    def save_endpoint_group(self, user_id: int, name: str, model: str, api_key: str,
                            endpoints: list[str], group_id: int | None = None,
                            *, disable_thinking: bool = False,
                            system_type: str = 'system2') -> int:
        if system_type not in {'system1', 'system2'}:
            raise ValueError('Endpoint Group 类型无效')
        name, model = name.strip(), model.strip()
        if not name or len(name) > 80 or not model:
            raise ValueError('请填写 Group 名称（不超过 80 字）和模型名称')
        urls = parse_endpoints(json.dumps(endpoints, ensure_ascii=False))
        if not urls:
            raise ValueError('至少需要一个 Endpoint')
        with self.db.connect() as conn:
            if group_id:
                row = conn.execute('SELECT id FROM endpoint_groups WHERE id=? AND user_id=?',
                                   (group_id, user_id)).fetchone()
                if not row:
                    raise ValueError('Endpoint Group 不存在')
                conn.execute('''UPDATE endpoint_groups SET name=?,model=?,api_key=?,endpoints_json=?,next_index=0,
                                disable_thinking=?,system_type=?
                                WHERE id=? AND user_id=?''',
                             (name, model, api_key, json.dumps(urls), int(disable_thinking),
                              system_type, group_id, user_id))
                return group_id
            try:
                return conn.execute('''INSERT INTO endpoint_groups(user_id,name,model,api_key,endpoints_json,
                                       disable_thinking,system_type) VALUES(?,?,?,?,?,?,?)''',
                                    (user_id, name, model, api_key, json.dumps(urls),
                                     int(disable_thinking), system_type)).lastrowid
            except sqlite3.IntegrityError as exc:
                raise ValueError('Group 名称已存在') from exc

    def delete_endpoint_group(self, user_id: int, group_id: int):
        with self.db.connect() as conn:
            conn.execute('''UPDATE automation_settings SET enabled=0,
                            last_error='Endpoint Group 已删除，请重新配置自动化' WHERE user_id=?
                            AND (scan_llm_group_id=? OR metadata_llm_group_id=?)''',
                         (user_id, group_id, group_id))
            conn.execute('UPDATE user_settings SET scan_llm_group_id=NULL WHERE user_id=? AND scan_llm_group_id=?',
                         (user_id, group_id))
            conn.execute('UPDATE user_settings SET metadata_llm_group_id=NULL WHERE user_id=? AND metadata_llm_group_id=?',
                         (user_id, group_id))
            conn.execute('UPDATE automation_settings SET scan_llm_group_id=NULL WHERE user_id=? AND scan_llm_group_id=?',
                         (user_id, group_id))
            conn.execute('UPDATE automation_settings SET metadata_llm_group_id=NULL WHERE user_id=? AND metadata_llm_group_id=?',
                         (user_id, group_id))
            conn.execute('DELETE FROM endpoint_groups WHERE user_id=? AND id=?', (user_id, group_id))

    def automation(self, user_id: int) -> dict:
        with self.db.connect() as conn:
            conn.execute('INSERT OR IGNORE INTO automation_settings(user_id,interval_seconds) VALUES(?,?)',
                         (user_id, self.config.scan_interval_seconds))
            return dict(conn.execute('SELECT * FROM automation_settings WHERE user_id=?', (user_id,)).fetchone())

    def save_automation(self, user_id: int, *, enabled: bool, interval_seconds: int,
                        scan_use_llm: bool, scan_llm_detect: bool, scan_llm_group_id: int | None,
                        scan_skip_existing: bool, metadata_after_scan: bool,
                        metadata_mode: str, metadata_llm_group_id: int | None,
                        scan_llm_concurrency: int | None = None,
                        metadata_llm_concurrency: int | None = None):
        if metadata_mode not in {'missing', 'full'}:
            raise ValueError('自动元数据更新策略无效')
        groups = {item['id'] for item in self.endpoint_groups(user_id)}
        if scan_llm_group_id is not None and scan_llm_group_id not in groups:
            raise ValueError('扫描 Endpoint Group 不存在')
        if metadata_llm_group_id is not None and metadata_llm_group_id not in groups:
            raise ValueError('元数据 Endpoint Group 不存在')
        if enabled and (scan_use_llm or scan_llm_detect) and not scan_llm_group_id:
            raise ValueError('自动化扫描启用 LLM 时必须选择扫描 Group')
        if enabled and metadata_after_scan and not metadata_llm_group_id:
            raise ValueError('自动生成元数据时必须选择元数据 Group')
        if enabled and not any(root['enabled'] for root in self.roots(user_id)):
            raise ValueError('启动自动化前请先启用至少一个数据根目录')
        scan_concurrency = self._validated_llm_concurrency(
            user_id, scan_llm_group_id, scan_llm_concurrency)
        meta_concurrency = self._validated_llm_concurrency(
            user_id, metadata_llm_group_id, metadata_llm_concurrency)
        self.automation(user_id)
        with self.db.connect() as conn:
            conn.execute('''UPDATE automation_settings SET enabled=?,interval_seconds=?,scan_use_llm=?,
                            scan_llm_detect=?,scan_llm_group_id=?,scan_skip_existing=?,
                            metadata_after_scan=?,metadata_mode=?,metadata_llm_group_id=?,
                            scan_llm_concurrency=?,metadata_llm_concurrency=? WHERE user_id=?''',
                         (int(enabled), max(60, int(interval_seconds)), int(scan_use_llm),
                          int(scan_llm_detect), scan_llm_group_id, int(scan_skip_existing),
                          int(metadata_after_scan), metadata_mode, metadata_llm_group_id,
                          scan_concurrency, meta_concurrency, user_id))

    def export_automation(self, user_id: int) -> bytes:
        item = self.automation(user_id)
        names = {group['id']: group['name'] for group in self.endpoint_groups(user_id)}
        payload = {key: item[key] for key in ('enabled', 'interval_seconds', 'scan_use_llm',
                   'scan_llm_detect', 'scan_skip_existing', 'metadata_after_scan', 'metadata_mode',
                   'scan_llm_concurrency', 'metadata_llm_concurrency')}
        payload.update(version=1, scan_llm_group=names.get(item['scan_llm_group_id']),
                       metadata_llm_group=names.get(item['metadata_llm_group_id']))
        return json.dumps(payload, ensure_ascii=False, indent=2).encode('utf-8')

    def import_automation(self, user_id: int, raw: bytes):
        if len(raw) > 100_000:
            raise ValueError('自动化配置文件过大')
        payload = json.loads(raw)
        if not isinstance(payload, dict) or payload.get('version') != 1:
            raise ValueError('自动化配置版本无效')
        groups = {group['name']: group['id'] for group in self.endpoint_groups(user_id)}
        scan_name = payload.get('scan_llm_group')
        meta_name = payload.get('metadata_llm_group')
        if scan_name and scan_name not in groups or meta_name and meta_name not in groups:
            raise ValueError('导入的 Endpoint Group 名称不存在，请先在“配置”中创建同名 Group')
        self.save_automation(user_id, enabled=bool(payload.get('enabled')),
                             interval_seconds=int(payload.get('interval_seconds', 300)),
                             scan_use_llm=bool(payload.get('scan_use_llm')),
                             scan_llm_detect=bool(payload.get('scan_llm_detect')),
                             scan_llm_group_id=groups.get(scan_name),
                             scan_skip_existing=bool(payload.get('scan_skip_existing', True)),
                             metadata_after_scan=bool(payload.get('metadata_after_scan')),
                             metadata_mode=str(payload.get('metadata_mode', 'missing')),
                             metadata_llm_group_id=groups.get(meta_name),
                             scan_llm_concurrency=payload.get('scan_llm_concurrency', 0),
                             metadata_llm_concurrency=payload.get('metadata_llm_concurrency', 0))

    def save_scan_options(self, user_id: int, use_llm: bool, group_id: int | None,
                          skip_existing: bool = True, detect_llm: bool = False,
                          concurrency: int | None = None, whitelist_only: bool = False):
        if group_id and not any(group['id'] == group_id for group in self.endpoint_groups(user_id)):
            raise ValueError('Endpoint Group 不存在')
        if (use_llm or detect_llm) and not group_id:
            raise ValueError('启用 LLM 前请先选择 Endpoint Group')
        concurrency = self._validated_llm_concurrency(user_id, group_id, concurrency)
        with self.db.connect() as conn:
            conn.execute('''UPDATE user_settings SET scan_use_llm=?,scan_llm_detect=?,scan_llm_group_id=?,
                            scan_skip_existing=?,scan_llm_concurrency=?,scan_whitelist_only=? WHERE user_id=?''',
                         (int(use_llm), int(detect_llm), group_id, int(skip_existing),
                          concurrency, int(whitelist_only), user_id))

    def save_scan_schedule(self, user_id: int, enabled: bool, interval_seconds: int):
        with self.db.connect() as conn:
            conn.execute('UPDATE user_settings SET scan_enabled=?,scan_interval_seconds=? WHERE user_id=?',
                         (int(enabled), max(60, int(interval_seconds)), user_id))

    def save_metadata_options(self, user_id: int, group_id: int | None,
                              auto_metadata: bool, mode: str,
                              concurrency: int | None = None):
        if group_id and not any(group['id'] == group_id for group in self.endpoint_groups(user_id)):
            raise ValueError('Endpoint Group 不存在')
        if mode not in {'missing', 'full'}:
            raise ValueError('元信息刷新模式无效')
        settings = self.settings(user_id)
        if auto_metadata and not group_id and not ((settings['vllm_endpoint'] or self.config.vllm_endpoint)
                                                   and (settings['vllm_model'] or self.config.vllm_model)):
            raise ValueError('启用自动元数据生成前请先选择 Endpoint Group')
        concurrency = self._validated_llm_concurrency(user_id, group_id, concurrency)
        with self.db.connect() as conn:
            conn.execute('''UPDATE user_settings SET metadata_llm_group_id=?,auto_metadata=?,
                            metadata_mode=?,metadata_llm_concurrency=? WHERE user_id=?''',
                         (group_id, int(auto_metadata), mode, concurrency, user_id))

    def test_endpoint(self, user_id: int, group_id: int, endpoint: str) -> str:
        group = next((item for item in self.endpoint_groups(user_id) if item['id'] == group_id), None)
        if not group or endpoint not in group['endpoints']:
            raise ValueError('Endpoint 不属于当前用户的 Group')
        return request_completion(endpoint, group['model'], group['api_key'],
                                  [{'role': 'user', 'content': '请只回复 OK'}],
                                  60,
                                  disable_thinking=bool(group['disable_thinking']))[:200]

    def scan_status(self, user_id: int) -> dict:
        with self._scan_progress_lock:
            state = dict(self._scan_progress.get(user_id, {'phase': 'idle'}))
        if state['phase'] not in {'scanning', 'screening', 'naming', 'pausing', 'terminating'}:
            checkpoint = self.db.one('SELECT payload_json,status FROM scan_checkpoints WHERE user_id=?',
                                     (user_id,))
            if checkpoint and checkpoint['status'] == 'terminating':
                with self.db.connect() as conn:
                    conn.execute("DELETE FROM scan_checkpoints WHERE user_id=? AND status='terminating'",
                                 (user_id,))
                state.update(phase='terminated', resumable=False)
                return state
            state['resumable'] = bool(checkpoint and checkpoint['status'] != 'terminating')
            if checkpoint and state['phase'] == 'idle':
                saved = json.loads(checkpoint['payload_json'])
                phase = 'paused' if checkpoint['status'] in {'paused', 'pausing'} else (
                    'terminated' if checkpoint['status'] == 'terminating' else 'interrupted')
                state.update(phase=phase, root_index=saved['next_root_index'],
                             root_count=len(saved['roots']))
        return state

    def _set_scan_progress(self, user_id: int, **values):
        with self._scan_progress_lock:
            self._scan_progress.setdefault(user_id, {}).update(values)

    def pause_scan(self, user_id: int) -> bool:
        with self._scan_progress_lock:
            signal = self._scan_cancel.get(user_id)
            phase = self._scan_progress.get(user_id, {}).get('phase')
            if not signal or signal.is_set() or phase not in {'scanning', 'screening', 'naming'}:
                return False
            self._scan_action[user_id] = 'pause'
            signal.set()
            self._scan_progress.setdefault(user_id, {})['phase'] = 'pausing'
        with self.db.connect() as conn:
            conn.execute("UPDATE scan_checkpoints SET status='pausing' WHERE user_id=? AND status='active'",
                         (user_id,))
        return True

    def terminate_scan(self, user_id: int) -> bool:
        with self._scan_progress_lock:
            signal = self._scan_cancel.get(user_id)
            phase = self._scan_progress.get(user_id, {}).get('phase')
            if signal and phase in {'scanning', 'screening', 'naming', 'pausing'}:
                self._scan_action[user_id] = 'terminate'
                signal.set()
                self._scan_progress.setdefault(user_id, {})['phase'] = 'terminating'
            else:
                signal = None
        if signal:
            with self.db.connect() as conn:
                conn.execute("""UPDATE scan_checkpoints SET status='terminating'
                                WHERE user_id=? AND status IN ('active','pausing')""", (user_id,))
            return True
        checkpoint = self.db.one('SELECT payload_json FROM scan_checkpoints WHERE user_id=?', (user_id,))
        with self.db.connect() as conn:
            removed = conn.execute('DELETE FROM scan_checkpoints WHERE user_id=?', (user_id,)).rowcount
        if removed:
            state = json.loads(checkpoint['payload_json']) if checkpoint else {}
            self._record_scan_report(user_id, state.get('scan_id') or uuid.uuid4().hex[:12],
                                     state.get('started_at') or datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S'),
                                     'terminated', state.get('results', []), 0)
            self._set_scan_progress(user_id, phase='terminated', resumable=False)
        return bool(removed)

    def cancel_scan(self, user_id: int) -> bool:
        return self.terminate_scan(user_id)

    def _save_scan_checkpoint(self, user_id: int, state: dict, *, reset_status: bool = False):
        with self.db.connect() as conn:
            conn.execute('''INSERT INTO scan_checkpoints(user_id,payload_json,updated_at)
                            VALUES(?,?,CURRENT_TIMESTAMP)
                            ON CONFLICT(user_id) DO UPDATE SET payload_json=excluded.payload_json,
                            updated_at=CURRENT_TIMESTAMP,
                            status=CASE WHEN ? THEN 'active' ELSE scan_checkpoints.status END''',
                         (user_id, json.dumps(state, ensure_ascii=False), int(reset_status)))

    def _record_scan_report(self, user_id: int, scan_id: str, started_at: str,
                            status: str, results: list[dict], elapsed: float,
                            error: str = '') -> None:
        roots = [{key: value for key, value in result.items() if key != 'new_dataset_ids'} |
                 {'new_datasets': len(result.get('new_dataset_ids', []))}
                 for result in results]
        payload = {'scan_id': scan_id, 'roots': roots, 'root_count': len(roots),
                   'recognized_datasets': sum(result.get('datasets', 0) for result in results),
                   'new_datasets': sum(len(result.get('new_dataset_ids', [])) for result in results),
                   'error_count': sum(bool(result.get('error')) for result in results),
                   'elapsed_seconds': round(elapsed, 1), 'error': error}
        with self.db.connect() as conn:
            conn.execute('''INSERT INTO scan_reports(user_id,started_at,status,payload_json)
                            VALUES(?,?,?,?)''',
                         (user_id, started_at, status, json.dumps(payload, ensure_ascii=False)))

    def report_list(self, user_id: int, kind: str, *, before_id: int | None = None,
                    limit: int = 20) -> dict:
        if kind not in {'scan', 'metadata'}:
            raise ValueError('报告类型无效')
        table = 'scan_reports' if kind == 'scan' else 'metadata_reports'
        page_size = max(1, min(int(limit), 100))
        cursor = ' AND r.id<?' if before_id is not None else ''
        params = (user_id, int(before_id), page_size + 1) if before_id is not None else (user_id, page_size + 1)
        rows = [dict(row) for row in self.db.all(
            f'''SELECT r.id,r.finished_at,r.payload_json,u.username,
                       {'r.status' if kind == 'scan' else "'' AS status"}
                FROM {table} r JOIN users u ON u.id=r.user_id
                WHERE r.user_id=?{cursor} ORDER BY r.id DESC LIMIT ?''', params)]
        for row in rows:
            payload = json.loads(row.pop('payload_json'))
            row['recognized_datasets'] = payload.get('recognized_datasets', payload.get('done', 0))
            row['status'] = row['status'] or payload.get('status', '')
        return {'items': rows[:page_size], 'has_more': len(rows) > page_size}

    def report_detail(self, user_id: int, kind: str, report_id: int) -> dict:
        if kind not in {'scan', 'metadata'}:
            raise ValueError('报告类型无效')
        table = 'scan_reports' if kind == 'scan' else 'metadata_reports'
        row = self.db.one(f'''SELECT r.*,u.username FROM {table} r JOIN users u ON u.id=r.user_id
                             WHERE r.user_id=? AND r.id=?''', (user_id, report_id))
        if not row:
            raise ValueError('报告不存在或无权访问')
        result = dict(row)
        result['payload'] = json.loads(result.pop('payload_json'))
        return result

    def resume_scan(self, user_id: int, *, management_access: bool = False) -> list[dict]:
        self._require_catalog_write(management_access)
        row = self.db.one('SELECT payload_json,status FROM scan_checkpoints WHERE user_id=?', (user_id,))
        if not row or row['status'] == 'terminating':
            raise ValueError('没有可继续的路径扫描')
        state = json.loads(row['payload_json'])
        options = state['options']
        return self.scan(user_id, bool(options['use_llm']), options['group_id'],
                         bool(options['skip_existing']), bool(options['detect_llm']),
                         options.get('concurrency', 0),
                         whitelist_only=bool(options.get('whitelist_only', False)),
                         _resume=state, management_access=management_access)

    def scan(self, user_id: int, use_llm: bool = False, group_id: int | None = None,
             skip_existing: bool = True, detect_llm: bool = False,
             concurrency: int | None = None,
             *, whitelist_only: bool = False, _resume: dict | None = None,
             management_access: bool = False) -> list[dict]:
        self._require_catalog_write(management_access)
        if not self._scan_lock.acquire(blocking=False):
            raise RuntimeError('已有扫描正在进行')
        started = time.monotonic()
        started_at = (_resume or {}).get('started_at') or datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
        scan_id = (_resume or {}).get('scan_id') or uuid.uuid4().hex[:12]
        stop = threading.Event()
        with self._scan_progress_lock:
            self._scan_cancel[user_id] = stop
            self._scan_action[user_id] = None
        try:
            if (use_llm or detect_llm) and not group_id:
                raise ValueError('启用 LLM 前请先选择 Endpoint Group')
            if group_id and not any(group['id'] == group_id for group in self.endpoint_groups(user_id)):
                raise ValueError('Endpoint Group 不存在')
            if concurrency is None:
                concurrency = self.settings(user_id)['scan_llm_concurrency']
            # Saved values can become stale when a Group loses endpoints; clamp at execution.
            effective_concurrency = group_parallelism(
                self.db, user_id, group_id, self.config.max_llm_concurrency, concurrency)
            configured_roots = self.roots(user_id)
            whitelist_rules = [rule for rule in self.rules(user_id) if rule['kind'] == 'allow']
            unmatched = [rule['path'] for rule in whitelist_rules
                         if not any(root['enabled'] and
                                    is_under(Path(rule['path']), Path(root['path']))
                                    for root in configured_roots)]
            if unmatched:
                raise ValueError(f'白名单路径不属于任何已启用的数据根目录；'
                                 f'请添加并启用对应根路径：{unmatched[:5]}')
            whitelist_by_root: dict[int, list[str]] = {}
            if whitelist_only:
                if not whitelist_rules:
                    raise ValueError('仅扫描白名单已启用，请先添加白名单路径')
                for rule in whitelist_rules:
                    path = Path(rule['path'])
                    owners = [root for root in configured_roots
                              if root['enabled'] and is_under(path, Path(root['path']))]
                    owner = max(owners, key=lambda item: len(item['path']))
                    whitelist_by_root.setdefault(owner['id'], []).append(str(path))
                active_roots = [root for root in configured_roots
                                if root['id'] in whitelist_by_root]
            else:
                active_roots = [root for root in configured_roots if root['enabled']]
            root_snapshot = [dict(id=root['id'], path=root['path'],
                                  **({'whitelist_paths': sorted(whitelist_by_root[root['id']])}
                                     if whitelist_only else {})) for root in active_roots]
            if _resume and root_snapshot != _resume['roots']:
                raise ValueError('数据根目录配置已改变，无法继续原扫描；请重新执行完整扫描')
            results = list(_resume['results']) if _resume else []
            next_index = int(_resume['next_root_index']) if _resume else 0
            if not 0 <= next_index <= len(active_roots):
                raise ValueError('扫描续算位置无效')
            if not _resume and self.db.one('SELECT 1 FROM scan_checkpoints WHERE user_id=?', (user_id,)):
                raise ValueError('已有暂停或中断的扫描，请先继续运行或终止任务')
            checkpoint = {'scan_id': scan_id, 'started_at': started_at, 'roots': root_snapshot,
                          'options': {'use_llm': bool(use_llm), 'group_id': group_id,
                                      'skip_existing': bool(skip_existing), 'detect_llm': bool(detect_llm),
                                      'concurrency': concurrency, 'whitelist_only': bool(whitelist_only)},
                          'next_root_index': next_index, 'stage': 'scanning', 'results': results}
            self._save_scan_checkpoint(user_id, checkpoint, reset_status=True)
            diagnostic_logger.info(
                '路径扫描开始 scan=%s user=%s resume=%s roots=%s skip_existing=%s '
                'detect_llm=%s use_llm=%s concurrency=%s whitelist_only=%s',
                scan_id, user_id, bool(_resume), len(active_roots), skip_existing,
                detect_llm, use_llm, effective_concurrency, whitelist_only)
            self._set_scan_progress(user_id, phase='scanning', root='', root_index=next_index,
                                    root_count=len(active_roots), directories=0, files=0,
                                    screened=0, screen_total=0, screen_failures=0, elapsed=0, error='',
                                    screen_stage='', prepare_done=0, prepare_total=0,
                                    prepared_candidates=0)
            stage_plan = ['目录遍历'] + (['候选样本准备', 'LLM 辅助检测'] if detect_llm else []) + [
                'L1 子集评分（超限时）', '注册写入'] + (['名称优化'] if use_llm else [])
            for index in range(next_index, len(active_roots)):
                root = active_roots[index]
                if stop.is_set():
                    raise ScanCancelled('用户已终止路径扫描')
                screen_failures = 0
                self._set_scan_progress(user_id, root=root['path'], root_index=index,
                                        directories=0, files=0)
                diagnostic_logger.info('路径扫描根目录开始 scan=%s user=%s root_id=%s root=%r index=%s/%s',
                                       scan_id, user_id, root['id'], root['path'], index + 1, len(active_roots))
                current_stage = '目录遍历'

                def log_scan_stage(stage: str, done: int | None = None, total: int | None = None,
                                   *, extra: str = ''):
                    nonlocal current_stage
                    current_stage = stage
                    position = stage_plan.index(stage)
                    percent = (_progress_percent(done, total) if done is not None and total is not None
                               else '未知（总量待发现）')
                    diagnostic_logger.info(
                        '路径扫描阶段进度 scan=%s user=%s root_id=%s root=%r '
                        'root_index=%s/%s stage=%s stage_index=%s/%s stage_percent=%s '
                        'remaining_stages=%s done=%s total=%s %s',
                        scan_id, user_id, root['id'], root['path'], index + 1, len(active_roots),
                        stage, position + 1, len(stage_plan), percent,
                        '→'.join(stage_plan[position + 1:]) or '无',
                        done if done is not None else '未知',
                        total if total is not None else '未知', extra)

                log_scan_stage('目录遍历', extra='目录总量未知，遍历阶段不估算百分比')
                traversal_complete_logged = False

                def mark_walk_complete():
                    nonlocal traversal_complete_logged
                    if not traversal_complete_logged:
                        log_scan_stage('目录遍历', 1, 1,
                                       extra=f'directories={self.scan_status(user_id).get("directories", 0)}')
                        traversal_complete_logged = True

                last_walk_log = started

                def update_walk(directories: int, files: int):
                    nonlocal last_walk_log
                    self._set_scan_progress(user_id, phase='scanning', directories=directories,
                                            files=files, elapsed=round(time.monotonic() - started, 1))
                    now = time.monotonic()
                    if now - last_walk_log >= 30:
                        diagnostic_logger.info(
                            '路径扫描遍历进度 scan=%s user=%s root_id=%s root_index=%s/%s '
                            'stage=目录遍历 stage_index=1/%s stage_percent=未知（总量待发现） '
                            'remaining_stages=%s directories=%s files=%s elapsed=%.1fs',
                            scan_id, user_id, root['id'], index + 1, len(active_roots),
                            len(stage_plan), '→'.join(stage_plan[1:]) or '无',
                            directories, files, now - started)
                        last_walk_log = now

                def filter_candidates(items):
                    nonlocal screen_failures
                    existing = {row['path'] for row in self.db.all(
                        'SELECT path FROM datasets WHERE user_id=? AND root_id=?', (user_id, root['id']))}
                    self._set_scan_progress(user_id, phase='screening', screen_stage='preparing',
                                            prepare_done=0, prepare_total=len(items),
                                            prepared_candidates=0, screened=0, screen_total=0)
                    mark_walk_complete()
                    log_scan_stage('候选样本准备', 0, len(items))
                    diagnostic_logger.info('路径扫描候选筛选开始 scan=%s user=%s root_id=%s candidates=%s',
                                           scan_id, user_id, root['id'], len(items))
                    last_prepare_log = time.monotonic()

                    def update_prepare(done: int, total: int, ready: int):
                        nonlocal last_prepare_log
                        self._set_scan_progress(user_id, prepare_done=done, prepare_total=total,
                                                prepared_candidates=ready,
                                                elapsed=round(time.monotonic() - started, 1))
                        now = time.monotonic()
                        if now - last_prepare_log >= 30 or done == total:
                            log_scan_stage('候选样本准备', done, total,
                                           extra=f'ready={ready} elapsed={now - started:.1f}s')
                            last_prepare_log = now

                    last_screen_log = time.monotonic()
                    screening_started = False

                    def update_screen(done: int, total: int):
                        nonlocal last_screen_log, screening_started
                        self._set_scan_progress(user_id, screen_stage='detecting',
                                                screened=done, screen_total=total,
                                                elapsed=round(time.monotonic() - started, 1))
                        now = time.monotonic()
                        if not screening_started or now - last_screen_log >= 30 or done == total:
                            log_scan_stage('LLM 辅助检测', done, total,
                                           extra=f'elapsed={now - started:.1f}s')
                            last_screen_log = now
                            screening_started = True

                    rejected, failures = screen_candidates(self.db, self.config, user_id, group_id,
                                                           items, existing, update_screen,
                                                           cancelled=stop.is_set,
                                                           concurrency=effective_concurrency,
                                                           prepare_progress=update_prepare)
                    screen_failures = failures
                    diagnostic_logger.info(
                        '路径扫描候选筛选结束 scan=%s user=%s root_id=%s rejected=%s failures=%s',
                        scan_id, user_id, root['id'], len(rejected), failures)
                    if rejected:
                        with self.db.connect() as conn:
                            conn.executemany('''INSERT INTO scan_rejections(user_id,root_id,path,reason)
                                                VALUES(?,?,?,?)''',
                                             [(user_id, root['id'], path, reason)
                                              for path, reason in rejected.items()])
                    self._set_scan_progress(user_id, screen_failures=
                                            self.scan_status(user_id).get('screen_failures', 0) + failures)
                    return set(rejected)

                scoring_triggered = False

                def score_candidates(nodes):
                    nonlocal scoring_triggered
                    scoring_triggered = True
                    mark_walk_complete()
                    log_scan_stage('L1 子集评分（超限时）', 0, len(nodes))
                    if not group_id:
                        raise ValueError('L1 子集候选超过 300 个；请在路径扫描中选择可用的 Endpoint Group 以进行 LLM 评分')
                    diagnostic_logger.info('路径扫描 L1 子集评分开始 scan=%s user=%s root_id=%s candidates=%s',
                                           scan_id, user_id, root['id'], len(nodes))
                    self._set_scan_progress(user_id, phase='screening', screened=0,
                                            screen_total=len(nodes), screen_stage='scoring')
                    last_score_log = time.monotonic()

                    def update_score(done: int, total: int):
                        nonlocal last_score_log
                        self._set_scan_progress(user_id, screened=done, screen_total=total,
                                                elapsed=round(time.monotonic() - started, 1))
                        now = time.monotonic()
                        if now - last_score_log >= 30 or done == total:
                            log_scan_stage('L1 子集评分（超限时）', done, total,
                                           extra=f'elapsed={now - started:.1f}s')
                            last_score_log = now

                    scores = score_dataset_directories(
                        self.db, self.config, user_id, group_id, nodes,
                        progress=update_score,
                        cancelled=stop.is_set, concurrency=effective_concurrency)
                    diagnostic_logger.info('路径扫描 L1 子集评分结束 scan=%s user=%s root_id=%s scored=%s',
                                           scan_id, user_id, root['id'], len(scores))
                    return scores

                last_registration_log = time.monotonic()

                def update_registration(done: int, total: int):
                    nonlocal last_registration_log
                    if done == 0:
                        mark_walk_complete()
                        if not scoring_triggered:
                            diagnostic_logger.info(
                                '路径扫描阶段进度 scan=%s user=%s root_id=%s '
                                'stage=L1 子集评分（超限时） stage_index=%s/%s '
                                'stage_status=skipped stage_percent=不适用 '
                                'remaining_stages=注册写入%s',
                                scan_id, user_id, root['id'], stage_plan.index('L1 子集评分（超限时）') + 1,
                                len(stage_plan), '→名称优化' if use_llm else '')
                    now = time.monotonic()
                    if done == 0 or now - last_registration_log >= 30 or done == total:
                        log_scan_stage('注册写入', done, total,
                                       extra=f'elapsed={now - started:.1f}s')
                        last_registration_log = now

                try:
                    result = scan_root(self.db, user_id, root['id'], root['path'],
                                       self.config.max_scan_seconds, skip_existing,
                                       progress=update_walk,
                                       candidate_filter=filter_candidates if detect_llm else None,
                                       cancelled=stop.is_set, candidate_scorer=score_candidates,
                                       registration_progress=update_registration,
                                       whitelist_only=whitelist_only,
                                       whitelist_paths=whitelist_by_root.get(root['id']))
                    result['llm_detection_failures'] = screen_failures
                    results.append(result)
                    if result.get('skipped'):
                        diagnostic_logger.info('路径扫描根目录跳过 scan=%s user=%s root_id=%s stage=%s',
                                               scan_id, user_id, root['id'], current_stage)
                    for limit in result.get('l1_limits', []):
                        diagnostic_logger.warning(
                            '路径扫描 L1 子集限额 scan=%s user=%s l1=%r candidates=%s selected=%s '
                            'whitelist_required=%s whitelist_over_limit=%s',
                            scan_id, user_id, limit['l1'], limit['candidates'], limit['selected'],
                            limit['whitelist_required'], limit['whitelist_over_limit'])
                    diagnostic_logger.info(
                        '路径扫描根目录完成 scan=%s user=%s root_id=%s datasets=%s new=%s '
                        'directories=%s rejected=%s skipped=%s seconds=%s',
                        scan_id, user_id, root['id'], result.get('datasets', 0),
                        len(result.get('new_dataset_ids', [])), result.get('directories', 0),
                        result.get('llm_rejected', 0), result.get('skipped', False), result.get('seconds', 0))
                except ScanCancelled:
                    raise
                except Exception as exc:
                    diagnostic_logger.exception(
                        '路径扫描根目录失败 scan=%s user=%s root_id=%s root=%r '
                        'stage=%s stage_index=%s/%s remaining_stages=%s',
                        scan_id, user_id, root['id'], root['path'], current_stage,
                        stage_plan.index(current_stage) + 1, len(stage_plan),
                        '→'.join(stage_plan[stage_plan.index(current_stage) + 1:]) or '无')
                    with self.db.connect() as conn:
                        conn.execute('UPDATE roots SET last_scan_error=? WHERE id=? AND user_id=?', (str(exc), root['id'], user_id))
                    results.append({'root': root['path'], 'error': str(exc)})
                checkpoint.update(next_root_index=index + 1, results=results)
                self._save_scan_checkpoint(user_id, checkpoint)
                self._set_scan_progress(user_id, root_index=index + 1,
                                        elapsed=round(time.monotonic() - started, 1))
            if stop.is_set():
                raise ScanCancelled('用户已终止路径扫描')
            if use_llm:
                checkpoint.update(stage='naming', next_root_index=len(active_roots))
                self._save_scan_checkpoint(user_id, checkpoint)
                self._set_scan_progress(user_id, phase='naming', naming_done=0, naming_total=0)
                diagnostic_logger.info('路径扫描命名开始 scan=%s user=%s', scan_id, user_id)
                new_ids = {dataset_id for result in results for dataset_id in result.get('new_dataset_ids', [])}
                missing_chinese_ids = {row['id'] for row in self.db.all(
                    "SELECT id FROM datasets WHERE user_id=? AND status='active' AND name_zh=''",
                    (user_id,))}
                if whitelist_only:
                    scanned_ids = {dataset_id for result in results
                                   for dataset_id in result.get('scanned_dataset_ids', [])}
                    missing_chinese_ids &= scanned_ids
                last_naming_log = time.monotonic()

                def update_naming(done: int, total: int):
                    nonlocal last_naming_log
                    self._set_scan_progress(user_id, naming_done=done, naming_total=total,
                                            elapsed=round(time.monotonic() - started, 1))
                    now = time.monotonic()
                    if done == 0 or now - last_naming_log >= 30 or done == total:
                        diagnostic_logger.info(
                            '路径扫描阶段进度 scan=%s user=%s stage=名称优化 stage_index=%s/%s '
                            'stage_percent=%s remaining_stages=无 done=%s total=%s elapsed=%.1fs',
                            scan_id, user_id, len(stage_plan), len(stage_plan),
                            _progress_percent(done, total), done, total, now - started)
                        last_naming_log = now

                self.optimize_dataset_names(user_id, group_id,
                                            (new_ids | missing_chinese_ids if skip_existing else
                                             scanned_ids if whitelist_only else None),
                                            progress=update_naming,
                                            cancelled=stop.is_set,
                                            concurrency=effective_concurrency)
                diagnostic_logger.info('路径扫描命名结束 scan=%s user=%s', scan_id, user_id)
            if stop.is_set():
                raise ScanCancelled('用户已终止路径扫描')
            with self.db.connect() as conn:
                conn.execute('DELETE FROM scan_checkpoints WHERE user_id=?', (user_id,))
            self._set_scan_progress(user_id, phase='done',
                                    error_count=sum(bool(row.get('error')) for row in results),
                                    recognized_datasets=sum(row.get('datasets', 0) for row in results),
                                    new_datasets=sum(len(row.get('new_dataset_ids', [])) for row in results),
                                    elapsed=round(time.monotonic() - started, 1))
            diagnostic_logger.info('路径扫描结束 scan=%s user=%s roots=%s errors=%s new=%s elapsed=%.1fs',
                                   scan_id, user_id, len(results), sum(bool(row.get('error')) for row in results),
                                   sum(len(row.get('new_dataset_ids', [])) for row in results),
                                   time.monotonic() - started)
            self._record_scan_report(user_id, scan_id, started_at,
                                     'partial' if any(row.get('error') for row in results) else 'done',
                                     results, time.monotonic() - started)
            return results
        except ScanCancelled:
            with self._scan_progress_lock:
                action = self._scan_action.get(user_id)
            if action == 'terminate':
                with self.db.connect() as conn:
                    conn.execute('DELETE FROM scan_checkpoints WHERE user_id=?', (user_id,))
                phase = 'terminated'
            else:
                with self.db.connect() as conn:
                    conn.execute("UPDATE scan_checkpoints SET status='paused' WHERE user_id=?", (user_id,))
                phase = 'paused'
            self._set_scan_progress(user_id, phase=phase,
                                    elapsed=round(time.monotonic() - started, 1))
            diagnostic_logger.warning('路径扫描%s scan=%s user=%s elapsed=%.1fs',
                                      '终止' if phase == 'terminated' else '暂停',
                                      scan_id, user_id, time.monotonic() - started)
            if phase == 'terminated':
                self._record_scan_report(user_id, scan_id, started_at, phase,
                                         results if 'results' in locals() else [],
                                         time.monotonic() - started)
            prior = results if 'results' in locals() else []
            return prior + [{phase: True}]
        except Exception as exc:
            diagnostic_logger.exception('路径扫描失败 scan=%s user=%s elapsed=%.1fs',
                                        scan_id, user_id, time.monotonic() - started)
            self._record_scan_report(user_id, scan_id, started_at, 'error',
                                     results if 'results' in locals() else [],
                                     time.monotonic() - started, str(exc))
            self._set_scan_progress(user_id, phase='error', error=str(exc),
                                    elapsed=round(time.monotonic() - started, 1))
            raise
        finally:
            with self._scan_progress_lock:
                self._scan_cancel.pop(user_id, None)
                self._scan_action.pop(user_id, None)
            self._scan_lock.release()

    def optimize_dataset_names(self, user_id: int, group_id: int,
                               dataset_ids: set[int] | None = None,
                               progress=None, cancelled=None,
                               concurrency: int | None = None):
        items = [item for item in self.datasets(user_id)
                 if item['name_source'] != 'manual'
                 and (item['name_source'] != 'llm' or not item.get('name_zh'))
                 and (dataset_ids is None or item['id'] in dataset_ids)]
        if progress:
            progress(0, len(items))
        workers = group_parallelism(self.db, user_id, group_id, self.config.max_llm_concurrency,
                                    concurrency) if items else 1
        batch_size = max(1, min(20, len(items) // workers))
        batches = [items[start:start + batch_size]
                   for start in range(0, len(items), batch_size)]

        def name_batch(batch: list[dict]) -> tuple[list[dict], set[int]]:
            if cancelled and cancelled():
                raise ScanCancelled('用户已终止路径扫描')
            prompt = [{'id': item['id'], 'path': item['path'], 'level': item['level'],
                       'default_name': item['name']} for item in batch]
            response_format = {'type': 'json_schema', 'json_schema': {
                'name': 'dataset_names', 'schema': {
                    'type': 'object', 'properties': {'names': {
                        'type': 'array', 'items': {'type': 'object', 'properties': {
                            'id': {'type': 'integer', 'enum': [item['id'] for item in batch]},
                            'name': {'type': 'string'}, 'name_zh': {'type': 'string'},
                        }, 'required': ['id', 'name', 'name_zh'], 'additionalProperties': False},
                    }}, 'required': ['names'], 'additionalProperties': False,
                }}}
            content, _ = group_completion(self.db, self.config, user_id, group_id, [
                {'role': 'system', 'content': '你是数据集目录命名助手。根据目录结构优化数据集显示名称。'
                 '英文 name 沿用原有命名口径：简洁、保留关键系列与子集信息，不改变路径，不编造来源。'
                 '另给出简短的中文 name_zh；专业名词、模型名、系列名保留英文，不生造翻译。'
                 '每个输入 id 都应返回。仅输出 JSON 对象 {"names":[{"id":1,"name":"English name",'
                 '"name_zh":"简短中文名"}]}。'},
                {'role': 'user', 'content': json.dumps(prompt, ensure_ascii=False)},
            ], response_format=response_format)
            if cancelled and cancelled():
                raise ScanCancelled('用户已终止路径扫描')
            if content.startswith('```'):
                content = content.split('\n', 1)[-1].rsplit('```', 1)[0].strip()
            try:
                named = json.loads(content)
            except ValueError as exc:
                raise ValueError('LLM 返回的名称不是合法 JSON') from exc
            if isinstance(named, dict):
                named = named.get('names')
            if not isinstance(named, list):
                raise ValueError('LLM 返回的名称列表格式无效')
            return named, {item['id'] for item in batch}

        done = 0
        for batch, (named, allowed) in completed_batches(batches, workers, name_batch, cancelled):
            originals = {item['id']: item for item in batch}
            updates = []
            for item in named:
                if not isinstance(item, dict):
                    continue
                try:
                    dataset_id = int(item.get('id'))
                except (ValueError, TypeError):
                    continue
                name = str(item.get('name', '')).strip()[:160]
                name_zh = str(item.get('name_zh') or '').strip()[:80]
                if dataset_id in allowed and name:
                    original = originals[dataset_id]
                    original_is_english = not any('\u4e00' <= char <= '\u9fff'
                                                  for char in original['name'])
                    english_name = (original['name'] if original['name_source'] == 'llm'
                                    and original_is_english else name)
                    if not any('\u4e00' <= char <= '\u9fff' for char in name_zh):
                        name_zh = original.get('name_zh') or ''
                    updates.append((english_name, name_zh, dataset_id, user_id))
            if updates:
                with self.db.connect() as conn:
                    conn.executemany("""UPDATE datasets SET name=?,name_zh=?,name_source='llm'
                                        WHERE id=? AND user_id=?""", updates)
            if progress:
                done += len(batch)
                progress(done, len(items))

    def datasets(self, user_id: int, query: str = ''):
        rows = self.db.all("SELECT * FROM datasets WHERE user_id=? AND status='active' ORDER BY level,path", (user_id,))
        items = [dict(row) for row in rows]
        query = query.strip().lower()
        if query:
            items = [item for item in items if query in (
                item['name'] + ' ' + (item.get('name_zh') or '') + ' ' + item['path'] + ' '
                + item['description'] + ' ' + item['tags_json']).lower()]
        return items

    def datasets_for_dashboard(self, user_id: int) -> list[dict]:
        return [dict(row) for row in self.db.cached_all(
            "SELECT * FROM datasets WHERE user_id=? AND status='active' ORDER BY level,path", (user_id,))]

    def datasets_for_exploration(self, user_id: int) -> list[dict]:
        """Load only fields needed by tree/search cards, not large metadata evidence blobs."""
        sql = '''SELECT d.id,d.user_id,d.root_id,d.path,d.name,d.name_zh,d.parent_id,d.level,
            d.total_bytes,d.file_count,d.formats,d.tags_json,d.description,d.readme_path,d.sample_paths,
            d.metadata_updated_at
            FROM datasets d WHERE d.user_id=? AND d.status='active'
            ORDER BY d.level,d.path'''
        params = (user_id,)
        started = time.monotonic()
        with self.db.cached_connect() as conn:
            acquired = time.monotonic()
            cursor = conn.execute(sql, params)
            executed = time.monotonic()
            rows = cursor.fetchall()
            fetched = time.monotonic()
            items = [dict(row) for row in rows]
            converted = time.monotonic()
            total_ms = round((converted - started) * 1000)
            diagnostic_logger.info(
                'SQL 耗时 name=datasets_for_exploration user=%s rows=%s '
                'connection_ms=%d execute_ms=%d fetch_ms=%d convert_ms=%d total_ms=%d',
                user_id, len(items), round((acquired - started) * 1000),
                round((executed - acquired) * 1000), round((fetched - executed) * 1000),
                round((converted - fetched) * 1000), total_ms)
            if total_ms >= 1000:
                try:
                    plan = [row['detail'] for row in conn.execute('EXPLAIN QUERY PLAN ' + sql, params)]
                    diagnostic_logger.info('SQL 查询计划 name=datasets_for_exploration steps=%s',
                                           json.dumps(plan, ensure_ascii=False))
                except sqlite3.Error:
                    diagnostic_logger.exception('SQL 查询计划获取失败 name=datasets_for_exploration')
        # Recognition results must reflect the working database immediately.
        quality_ids = {row['dataset_id'] for row in self.db.all(
            "SELECT DISTINCT dataset_id FROM quality_results WHERE user_id=? AND recognizer='propella'",
            (user_id,))}
        content_ids = {row['dataset_id'] for row in self.db.all(
            'SELECT DISTINCT dataset_id FROM content_results WHERE user_id=?', (user_id,))}
        for item in items:
            item['has_quality_report'] = item['id'] in quality_ids
            item['has_content_report'] = item['id'] in content_ids
        return items

    def registered_leaf_search_options(self, user_id: int) -> list[dict]:
        """Load SQL exploration search options once, then search them in memory."""
        rows = self.db.cached_all('''SELECT id,parent_id,name,name_zh,path,level,direct_data_files
            FROM datasets WHERE user_id=? AND status='active' ''', (user_id,))
        parent_ids = {row['parent_id'] for row in rows if row['parent_id'] is not None}
        items = [dict(row) for row in rows
                 if row['direct_data_files'] > 0 and row['id'] not in parent_ids]
        items.sort(key=lambda item: (-item['level'], item['path']))
        return items

    def dataset_directory_creation_times(self, user_id: int) -> dict[int, float | None]:
        """Fill missing filesystem birth times on demand, outside the DB transaction."""
        rows = self.db.all('''SELECT id,path,directory_created_at,directory_creation_checked_at
            FROM datasets WHERE user_id=? AND status='active' ''', (user_id,))
        results = {row['id']: row['directory_created_at'] for row in rows}
        pending = [(row['id'], row['path']) for row in rows
                   if row['directory_creation_checked_at'] is None]
        if not pending:
            return results
        with ThreadPoolExecutor(max_workers=8, thread_name_prefix='directory-birthtime') as executor:
            timestamps = list(executor.map(lambda item: directory_creation_time(item[1]), pending))
        updates = [(timestamp, user_id, dataset_id, path)
                   for (dataset_id, path), timestamp in zip(pending, timestamps)]
        with self.db.connect() as conn:
            conn.executemany('''UPDATE datasets SET directory_created_at=?,
                directory_creation_checked_at=CURRENT_TIMESTAMP
                WHERE user_id=? AND id=? AND path=?''', updates)
        results.update((dataset_id, timestamp)
                       for (dataset_id, _), timestamp in zip(pending, timestamps))
        return results

    def quality_eligible_datasets(self, user_id: int) -> list[dict]:
        """Leaf registrations with data files and at most one recognized README."""
        return [dict(row) for row in self.db.all('''SELECT d.id,d.name,d.name_zh,d.path,d.level,
                d.parent_id,d.direct_files,d.direct_data_files
            FROM datasets d
            WHERE d.user_id=? AND d.status='active'
              AND d.direct_data_files>0 AND (d.direct_files=d.direct_data_files
                OR (d.readme_path IS NOT NULL AND d.direct_files=d.direct_data_files+1))
              AND NOT EXISTS (
                SELECT 1 FROM datasets child
                WHERE child.user_id=d.user_id AND child.parent_id=d.id AND child.status='active'
              )
            ORDER BY d.level,d.path''', (user_id,))]

    def _quality_targets(self, user_id: int, dataset_ids: list[int] | None) -> list[dict]:
        eligible = self.quality_eligible_datasets(user_id)
        if dataset_ids is None:
            return eligible
        selected = {int(dataset_id) for dataset_id in dataset_ids}
        if not selected:
            raise ValueError('请至少选择一个数据集')
        rows = [dict(row) for row in self.db.all(
            "SELECT id,parent_id FROM datasets WHERE user_id=? AND status='active'", (user_id,))]
        by_id = {row['id']: row for row in rows}
        if not selected <= set(by_id):
            raise ValueError('部分数据集不存在或无权访问')

        def selected_or_descendant(dataset_id: int) -> bool:
            current: int | None = dataset_id
            seen = set()
            while current is not None and current not in seen:
                if current in selected:
                    return True
                seen.add(current)
                row = by_id.get(current)
                current = row['parent_id'] if row else None
            return False

        return [item for item in eligible if selected_or_descendant(item['id'])]

    def preferred_propella_group(self, user_id: int) -> dict | None:
        """Choose the most relevant configured Group for one-click Propella submission."""
        groups = self.endpoint_groups(user_id)
        if not groups:
            return None
        by_id = {int(group['id']): group for group in groups}
        recent = self.db.one('''SELECT endpoint_group_id FROM quality_jobs
            WHERE user_id=? ORDER BY id DESC LIMIT 1''', (user_id,))
        if recent and int(recent['endpoint_group_id']) in by_id:
            return by_id[int(recent['endpoint_group_id'])]
        propella_groups = [group for group in groups if 'propella' in (
            f"{group.get('name', '')} {group.get('model', '')}").lower()]
        if len(propella_groups) == 1:
            return propella_groups[0]
        if len(groups) == 1:
            return groups[0]
        return None

    def enqueue_propella_quality(self, user_id: int, group_id: int,
                                 dataset_ids: list[int] | None = None,
                                 sample_limit: int = 100_000,
                                 sampling_method: str = 'file_prefix',
                                 concurrency: int | float = 1,
                                 skip_recognized: bool = False,
                                 skip_blacklist: bool = True,
                                 auto_blacklist: bool = False,
                                 front: bool = False,
                                 management_access: bool = False,
                                 workflow_id: int | None = None) -> dict:
        self._require_catalog_write(management_access)
        from .propella_quality import PROPELLA_SAMPLING_METHODS
        if sampling_method not in PROPELLA_SAMPLING_METHODS:
            raise ValueError(f'不支持的质量识别抽样方法：{sampling_method}')
        group = next((item for item in self.endpoint_groups(user_id) if item['id'] == group_id), None)
        if not group:
            raise ValueError('质量识别 Endpoint Group 不存在')
        if not group['model'] or not group['endpoints']:
            raise ValueError('质量识别 Endpoint Group 需要模型名称和至少一个地址')
        if concurrency is None:
            raise ValueError('请设置质量识别 Endpoint 请求并发度')
        llm_concurrency = self._validated_llm_concurrency(user_id, group_id, concurrency)
        if llm_concurrency < 1:
            raise ValueError('质量识别 Endpoint 请求并发度至少为 1')
        sample_limit = int(sample_limit)
        if sample_limit < 1:
            raise ValueError('每个数据集抽样条数至少为 1')
        targets = self._quality_targets(user_id, dataset_ids)
        if not targets:
            raise ValueError('所选范围内没有“目录仅含数据文件”的叶子数据集')
        with self.db.connect() as conn:
            if not front and workflow_id is None and conn.execute("""SELECT 1 FROM quality_jobs WHERE user_id=? AND workflow_id IS NULL
                    AND status IN ('pending','running','paused') LIMIT 1""", (user_id,)).fetchone():
                raise ValueError('已有未结束的质量识别批次，请继续或终止后再开始新批次')
            recognized = set()
            if skip_recognized:
                recognized = {row['dataset_id'] for row in conn.execute('''
                    SELECT DISTINCT dataset_id FROM quality_results
                    WHERE user_id=? AND recognizer='propella' AND result_kind='direct'
                      AND valid_annotations>0''', (user_id,))}
            blacklisted = ({row['dataset_id'] for row in conn.execute(
                'SELECT dataset_id FROM quality_blacklist WHERE user_id=?', (user_id,))}
                if skip_blacklist else set())
            active_ids = {row['dataset_id'] for row in conn.execute('''SELECT dataset_id
                FROM quality_jobs WHERE user_id=? AND status IN ('pending','running','paused')''',
                (user_id,))}
            batch_id = conn.execute('''INSERT INTO quality_batches(
                user_id,recognizer,endpoint_group_id,auto_blacklist) VALUES(?,?,?,?)''',
                (user_id, 'propella', group_id, int(auto_blacklist))).lastrowid
            queued = skipped_recognized = skipped_active = skipped_blacklist = 0
            pending_rows = []
            for item in targets:
                if item['id'] in recognized:
                    skipped_recognized += 1
                    continue
                if item['id'] in blacklisted:
                    skipped_blacklist += 1
                    continue
                if item['id'] in active_ids:
                    skipped_active += 1
                    continue
                pending_rows.append((user_id, batch_id, item['id'], group_id, sample_limit,
                                     sampling_method, llm_concurrency, int(front), workflow_id))
                queued += 1
            if not queued:
                conn.execute('DELETE FROM quality_batches WHERE id=?', (batch_id,))
                if skipped_recognized or skipped_blacklist or (workflow_id is not None and skipped_active):
                    return {'batch_id': None, 'queued': 0, 'eligible': len(targets),
                            'skipped_recognized': skipped_recognized,
                            'skipped_blacklist': skipped_blacklist,
                            'skipped_active': skipped_active}
                raise ValueError('目标数据集已有执行中的质量识别任务')
            conn.executemany('''INSERT INTO quality_jobs(
                user_id,batch_id,dataset_id,endpoint_group_id,sample_limit,sampling_method,
                llm_concurrency,priority,workflow_id) VALUES(?,?,?,?,?,?,?,?,?)''', pending_rows)
            conn.execute('UPDATE quality_batches SET total=?,remaining=? WHERE id=?',
                         (queued, queued, batch_id))
        return {'batch_id': batch_id, 'queued': queued, 'eligible': len(targets),
                'skipped_recognized': skipped_recognized,
                'skipped_blacklist': skipped_blacklist, 'skipped_active': skipped_active}

    def quality_progress(self, user_id: int, *, page: int = 1, page_size: int = 20,
                         include_jobs: bool = True,
                         statuses: list[str] | None = None) -> dict:
        allowed_statuses = {'pending', 'running', 'paused', 'done', 'failed', 'terminated'}
        selected_statuses = set(statuses or [])
        if selected_statuses - allowed_statuses:
            raise ValueError('质量识别任务状态筛选无效')
        page_size = max(1, min(int(page_size), 100))
        page = max(1, int(page))
        batch = self.db.one(
            '''SELECT b.* FROM quality_batches b WHERE b.user_id=?
               AND EXISTS (SELECT 1 FROM quality_jobs j WHERE j.batch_id=b.id
                           AND j.workflow_id IS NULL)
               ORDER BY b.id DESC LIMIT 1''', (user_id,))
        if not batch:
            return {'total': 0, 'remaining': 0, 'done': 0, 'failed': 0, 'pending': 0,
                    'running': 0, 'paused': 0, 'terminated': 0, 'resumable': 0,
                    'page': 1, 'page_size': page_size, 'page_count': 1,
                    'filtered_total': 0, 'jobs': []}
        counts = {row['status']: row['n'] for row in self.db.all(
            'SELECT status,COUNT(*) AS n FROM quality_jobs WHERE user_id=? AND batch_id=? GROUP BY status',
            (user_id, batch['id']))}
        filtered_total = (sum(counts.get(status, 0) for status in selected_statuses)
                          if selected_statuses else int(batch['total']))
        page_count = max(1, (filtered_total + page_size - 1) // page_size)
        page = min(page, page_count)
        jobs = []
        if include_jobs:
            status_clause = ''
            parameters: list = [user_id, batch['id']]
            if selected_statuses:
                status_clause = f" AND j.status IN ({','.join('?' for _ in selected_statuses)})"
                parameters.extend(sorted(selected_statuses))
            jobs = [dict(row) for row in self.db.all(f'''SELECT j.id,j.dataset_id,j.status,j.stage,
                    j.scanned_records,j.sampled_records,j.annotated_records,j.failed_records,
                    j.llm_concurrency,j.sample_limit,j.sampling_method,j.error,
                    d.name AS dataset_name,d.path AS dataset_path
                FROM quality_jobs j JOIN datasets d ON d.id=j.dataset_id AND d.user_id=j.user_id
                WHERE j.user_id=? AND j.batch_id=?{status_clause} ORDER BY j.id LIMIT ? OFFSET ?''',
                (*parameters, page_size, (page - 1) * page_size))]
        return {
            'batch_id': batch['id'], 'total': batch['total'], 'remaining': batch['remaining'],
            **{name: counts.get(name, 0) for name in (
                'pending', 'running', 'paused', 'done', 'failed', 'terminated')},
            'resumable': self._resumable_quality_count(user_id),
            'page': page, 'page_size': page_size, 'page_count': page_count,
            'filtered_total': filtered_total,
            'jobs': jobs,
        }

    def _latest_quality_pause_group(self, user_id: int) -> str | None:
        row = self.db.one('''SELECT pause_group_id FROM quality_jobs
            WHERE user_id=? AND pause_group_id IS NOT NULL AND status IN ('paused','running')
            ORDER BY id DESC LIMIT 1''', (user_id,))
        return row['pause_group_id'] if row else None

    def _resumable_quality_count(self, user_id: int) -> int:
        token = self._latest_quality_pause_group(user_id)
        if not token:
            return 0
        row = self.db.one('''SELECT COUNT(*) AS n FROM quality_jobs
            WHERE user_id=? AND pause_group_id=? AND status IN ('paused','running')''',
            (user_id, token))
        return int(row['n'])

    def pause_quality(self, user_id: int) -> dict:
        """Pause queued work immediately and running work at its next cooperative checkpoint."""
        token = uuid.uuid4().hex
        with self.db.connect() as conn:
            counts = {row['status']: row['n'] for row in conn.execute('''SELECT status,COUNT(*) AS n
                FROM quality_jobs WHERE user_id=? AND workflow_id IS NULL AND status IN ('pending','running') GROUP BY status''',
                (user_id,))}
            conn.execute('''UPDATE quality_jobs SET status='paused',stage='已暂停',
                cancel_requested=1,stop_action='pause',pause_group_id=?,finished_at=CURRENT_TIMESTAMP
                WHERE user_id=? AND workflow_id IS NULL AND status='pending' ''', (token, user_id))
            conn.execute('''UPDATE quality_jobs SET cancel_requested=1,stop_action='pause',pause_group_id=?
                WHERE user_id=? AND workflow_id IS NULL AND status='running' ''', (token, user_id))
        return {'queued_paused': counts.get('pending', 0),
                'running_pause_requested': counts.get('running', 0)}

    def resume_quality(self, user_id: int) -> int:
        """Resume the most recently paused set; an interrupted dataset restarts safely."""
        token = self._latest_quality_pause_group(user_id)
        if not token:
            return 0
        with self.db.connect() as conn:
            rows = list(conn.execute('''SELECT id,status FROM quality_jobs
                WHERE user_id=? AND pause_group_id=? AND status IN ('paused','running')''',
                (user_id, token)))
            conn.execute('''UPDATE quality_jobs SET status='pending',stage='等待继续执行',
                scanned_records=0,sampled_records=0,annotated_records=0,failed_records=0,
                cancel_requested=0,stop_action=NULL,pause_group_id=NULL,error=NULL,
                started_at=NULL,finished_at=NULL
                WHERE user_id=? AND pause_group_id=? AND status='paused' ''', (user_id, token))
            conn.execute('''UPDATE quality_jobs SET cancel_requested=0,stop_action=NULL,pause_group_id=NULL
                WHERE user_id=? AND pause_group_id=? AND status='running' ''', (user_id, token))
        return len(rows)

    def terminate_quality(self, user_id: int) -> dict:
        """Terminate unfinished quality jobs while retaining already saved results."""
        with self._job_lock, self.db.connect() as conn:
            active_id = (self._quality_job_id if self._quality_active is not None
                         and not self._quality_active.done() else None)
            counts = {row['status']: row['n'] for row in conn.execute('''SELECT status,COUNT(*) AS n
                FROM quality_jobs WHERE user_id=? AND workflow_id IS NULL AND status IN ('pending','paused','running') GROUP BY status''',
                (user_id,))}
            affected_batches = [row['batch_id'] for row in conn.execute('''SELECT DISTINCT batch_id
                FROM quality_jobs WHERE user_id=? AND workflow_id IS NULL AND status IN ('pending','paused','running')''',
                (user_id,))]
            conn.execute('''UPDATE quality_jobs SET status='terminated',stage='已终止',
                cancel_requested=1,stop_action='terminate',pause_group_id=NULL,
                finished_at=CURRENT_TIMESTAMP,error=NULL
                WHERE user_id=? AND workflow_id IS NULL AND status IN ('pending','paused')''', (user_id,))
            orphaned = conn.execute("""UPDATE quality_jobs SET status='terminated',stage='已终止',
                cancel_requested=1,stop_action='terminate',pause_group_id=NULL,
                finished_at=CURRENT_TIMESTAMP,error=NULL
                WHERE user_id=? AND workflow_id IS NULL AND status='running' AND id IS NOT ?""", (user_id, active_id)).rowcount
            conn.execute('''UPDATE quality_jobs SET cancel_requested=1,stop_action='terminate',pause_group_id=NULL
                WHERE user_id=? AND workflow_id IS NULL AND status='running' ''', (user_id,))
            for batch_id in affected_batches:
                conn.execute('''UPDATE quality_batches SET remaining=(SELECT COUNT(*) FROM quality_jobs
                    WHERE user_id=? AND batch_id=? AND status IN ('pending','running','paused'))
                    WHERE id=? AND user_id=?''', (user_id, batch_id, batch_id, user_id))
        return {'queued_terminated': counts.get('pending', 0) + counts.get('paused', 0),
                'orphaned_terminated': orphaned,
                'running_stop_requested': counts.get('running', 0) - orphaned}

    def _quality_job_cancelled(self, job_id: int, user_id: int) -> bool:
        row = self.db.one('SELECT cancel_requested FROM quality_jobs WHERE id=? AND user_id=?',
                          (job_id, user_id))
        return row is None or bool(row['cancel_requested'])

    def recover_interrupted_quality_jobs(self) -> int:
        with self.db.connect() as conn:
            terminated = list(conn.execute('''SELECT id,batch_id,user_id FROM quality_jobs
                WHERE status='running' AND stop_action='terminate' '''))
            if terminated:
                conn.execute('''UPDATE quality_jobs SET status='terminated',stage='已终止',
                    finished_at=CURRENT_TIMESTAMP WHERE status='running'
                    AND stop_action='terminate' ''')
                for row in terminated:
                    conn.execute('''UPDATE quality_batches SET remaining=MAX(0,remaining-1)
                        WHERE id=? AND user_id=?''', (row['batch_id'], row['user_id']))
            conn.execute('''UPDATE quality_jobs SET status='paused',stage='已暂停',
                finished_at=CURRENT_TIMESTAMP WHERE status='running' AND stop_action='pause' ''')
            return conn.execute('''UPDATE quality_jobs SET status='pending',stage='等待重试',
                started_at=NULL,error=NULL,cancel_requested=0,stop_action=NULL,pause_group_id=NULL
                WHERE status='running' AND stop_action IS NULL''').rowcount

    def dispatch_quality_jobs(self) -> int:
        with self._job_lock:
            if self._quality_active is not None:
                if not self._quality_active.done():
                    return 0
                try:
                    self._quality_active.result()
                except Exception:
                    diagnostic_logger.exception('质量识别后台任务异常退出 job=%s', self._quality_job_id)
                self._quality_active = None
                self._quality_job_id = None
            with self.db.connect() as conn:
                row = conn.execute('''SELECT * FROM quality_jobs WHERE status='pending'
                    ORDER BY priority DESC, CASE WHEN priority>0 THEN -id ELSE id END
                    LIMIT 1''').fetchone()
                if not row:
                    return 0
                job = dict(row)
                if conn.execute('''UPDATE quality_jobs SET status='running',stage='准备数据',
                        started_at=CURRENT_TIMESTAMP WHERE id=? AND status='pending' ''',
                        (job['id'],)).rowcount != 1:
                    return 0
            self._quality_job_id = job['id']
            self._quality_active = self._quality_executor.submit(self._process_quality_job, job)
            return 1

    def _save_propella_result(self, job: dict, result: dict) -> None:
        old_asset = None
        with self.db.connect() as conn:
            old = conn.execute('''SELECT asset_path FROM quality_results
                WHERE user_id=? AND dataset_id=? AND recognizer='propella'
                  AND endpoint_group_id=? AND model_name=?''',
                (job['user_id'], job['dataset_id'], job['endpoint_group_id'],
                 result['model_name'])).fetchone()
            old_asset = old['asset_path'] if old else None
            conn.execute('''INSERT INTO catalog_quality_results(
                    user_id,dataset_id,recognizer,endpoint_group_id,model_name,result_kind,
                    sample_size,source_records,valid_annotations,failed_annotations,
                    covered_children,total_children,stats_json,asset_path)
                VALUES(?,?,?,?,?,'direct',?,?,?,?,0,0,?,?)
                ON CONFLICT(dataset_id,recognizer,endpoint_group_id,model_name)
                DO UPDATE SET result_kind='direct',sample_size=excluded.sample_size,
                    source_records=excluded.source_records,valid_annotations=excluded.valid_annotations,
                    failed_annotations=excluded.failed_annotations,covered_children=0,total_children=0,
                    stats_json=excluded.stats_json,asset_path=excluded.asset_path,
                    updated_at=CURRENT_TIMESTAMP''',
                (job['user_id'], job['dataset_id'], 'propella', job['endpoint_group_id'],
                 result['model_name'], result['sample_size'], result['source_records'],
                 result['valid_annotations'], result['failed_annotations'],
                 json.dumps(result['stats'], ensure_ascii=False), result['asset_path']))
        if old_asset and old_asset != result['asset_path']:
            try:
                Path(old_asset).unlink(missing_ok=True)
            except OSError:
                diagnostic_logger.warning('旧 Propella 资产清理失败：%s', old_asset)
        self._aggregate_propella_ancestors(
            job['user_id'], job['dataset_id'], job['endpoint_group_id'], result['model_name'])

    def _aggregate_propella_ancestors(self, user_id: int, dataset_id: int,
                                      group_id: int, model_name: str) -> None:
        current = self.db.one('SELECT parent_id FROM datasets WHERE id=? AND user_id=?',
                              (dataset_id, user_id))
        parent_id = current['parent_id'] if current else None
        while parent_id:
            children = [row['id'] for row in self.db.all('''SELECT id FROM datasets
                WHERE user_id=? AND parent_id=? AND status='active' ORDER BY id''',
                (user_id, parent_id))]
            results = [dict(row) for row in self.db.all('''SELECT * FROM quality_results
                WHERE user_id=? AND dataset_id IN (SELECT id FROM datasets
                    WHERE user_id=? AND parent_id=? AND status='active')
                  AND recognizer='propella' AND endpoint_group_id=? AND model_name=?''',
                (user_id, user_id, parent_id, group_id, model_name))]
            if results:
                merged_counts: dict[str, Counter] = {}
                descriptions: list[str] = []
                for item in results:
                    stats = json.loads(item['stats_json'] or '{}')
                    for dimension, values in (stats.get('counts') or {}).items():
                        merged_counts.setdefault(dimension, Counter()).update(values)
                    for value in stats.get('description_examples') or []:
                        if len(descriptions) < 20:
                            descriptions.append(str(value))
                merged = {'counts': {key: dict(value) for key, value in merged_counts.items()},
                          'description_examples': descriptions}
                with self.db.connect() as conn:
                    conn.execute('''INSERT INTO catalog_quality_results(
                            user_id,dataset_id,recognizer,endpoint_group_id,model_name,result_kind,
                            sample_size,source_records,valid_annotations,failed_annotations,
                            covered_children,total_children,stats_json,asset_path)
                        VALUES(?,?,?,?,?,'aggregate',?,?,?,?,?,?,?,NULL)
                        ON CONFLICT(dataset_id,recognizer,endpoint_group_id,model_name)
                        DO UPDATE SET result_kind='aggregate',sample_size=excluded.sample_size,
                            source_records=excluded.source_records,
                            valid_annotations=excluded.valid_annotations,
                            failed_annotations=excluded.failed_annotations,
                            covered_children=excluded.covered_children,total_children=excluded.total_children,
                            stats_json=excluded.stats_json,asset_path=NULL,
                            updated_at=CURRENT_TIMESTAMP''',
                        (user_id, parent_id, 'propella', group_id, model_name,
                         sum(item['sample_size'] for item in results),
                         sum(item['source_records'] for item in results),
                         sum(item['valid_annotations'] for item in results),
                         sum(item['failed_annotations'] for item in results),
                         len(results), len(children), json.dumps(merged, ensure_ascii=False)))
            parent = self.db.one('SELECT parent_id FROM datasets WHERE id=? AND user_id=?',
                                 (parent_id, user_id))
            parent_id = parent['parent_id'] if parent else None

    def export_quality_results(self, user_id: int) -> bytes:
        """Export Propella statistics and direct annotation assets as a portable ZIP."""
        rows = [dict(row) for row in self.db.all('''SELECT r.*,d.path AS dataset_path,
                g.name AS group_name,g.model AS group_model
            FROM quality_results r JOIN datasets d
              ON d.id=r.dataset_id AND d.user_id=r.user_id
            LEFT JOIN endpoint_groups g
              ON g.id=r.endpoint_group_id AND g.user_id=r.user_id
            WHERE r.user_id=? AND r.recognizer='propella'
            ORDER BY r.dataset_id,r.updated_at,r.id''', (user_id,))]
        output = io.BytesIO()
        manifest = {'version': 1, 'recognizer': 'propella', 'results': []}
        with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_DEFLATED,
                             allowZip64=True) as archive:
            for row in rows:
                item = {
                    'dataset_path': row['dataset_path'], 'model_name': row['model_name'],
                    'group_name': row.get('group_name') or '',
                    'group_model': row.get('group_model') or '',
                    'result_kind': row['result_kind'], 'sample_size': row['sample_size'],
                    'source_records': row['source_records'],
                    'valid_annotations': row['valid_annotations'],
                    'failed_annotations': row['failed_annotations'],
                    'covered_children': row['covered_children'],
                    'total_children': row['total_children'],
                    'stats': json.loads(row['stats_json'] or '{}'),
                }
                asset = Path(row['asset_path']) if row.get('asset_path') else None
                if asset and asset.is_file():
                    asset_name = f'assets/result-{row["id"]}.jsonl.zst'
                    archive.write(asset, asset_name)
                    item['asset_file'] = asset_name
                manifest['results'].append(item)
            archive.writestr('manifest.json', json.dumps(
                manifest, ensure_ascii=False, indent=2).encode('utf-8'))
        return output.getvalue()

    def import_quality_results(self, user_id: int, raw: bytes, *,
                               management_access: bool = False) -> dict:
        """Import a quality result ZIP and map entries to registered datasets by path."""
        self._require_catalog_write(management_access)
        if len(raw) > 500_000_000:
            raise ValueError('质量识别结果导入文件不能超过 500 MB')
        try:
            archive = zipfile.ZipFile(io.BytesIO(raw), 'r')
        except (zipfile.BadZipFile, OSError) as exc:
            raise ValueError('质量识别结果不是有效的 ZIP 文件') from exc
        with archive:
            infos = archive.infolist()
            if len(infos) > 100_000 or sum(info.file_size for info in infos) > 2_000_000_000:
                raise ValueError('质量识别结果压缩包展开后过大')
            try:
                manifest = json.loads(archive.read('manifest.json'))
            except (KeyError, ValueError, UnicodeDecodeError) as exc:
                raise ValueError('质量识别结果缺少有效的 manifest.json') from exc
            if (not isinstance(manifest, dict) or manifest.get('version') != 1 or
                    manifest.get('recognizer') != 'propella' or
                    not isinstance(manifest.get('results'), list)):
                raise ValueError('质量识别结果文件格式无效')
            datasets = {str(Path(item['path']).resolve()): item for item in self.datasets(user_id)}
            groups = self.endpoint_groups(user_id)
            imported = 0
            skipped: list[str] = []
            old_assets: list[str] = []
            for index, item in enumerate(manifest['results']):
                if not isinstance(item, dict) or not isinstance(item.get('dataset_path'), str):
                    skipped.append(f'第 {index + 1} 项：格式无效')
                    continue
                source_path = item['dataset_path']
                dataset = datasets.get(str(Path(source_path).expanduser().resolve()))
                stats = item.get('stats')
                model_name = str(item.get('model_name') or '').strip()[:300]
                result_kind = item.get('result_kind')
                if not dataset or not model_name or result_kind not in {'direct', 'aggregate'} or not isinstance(stats, dict):
                    skipped.append(source_path)
                    continue
                group = next((group for group in groups
                              if group['name'] == item.get('group_name') and
                              group['model'] == item.get('group_model')), None)
                if not group:
                    group = next((group for group in groups
                                  if group['model'] == item.get('group_model')), None)
                group_id = int(group['id']) if group else 0
                asset_path = None
                asset_file = item.get('asset_file')
                if result_kind == 'direct' and isinstance(asset_file, str):
                    try:
                        info = archive.getinfo(asset_file)
                    except KeyError:
                        skipped.append(f'{source_path}（缺少标注资产）')
                        continue
                    if info.file_size > 1_000_000_000:
                        skipped.append(f'{source_path}（标注资产过大）')
                        continue
                    asset_dir = (self.config.artifacts / str(user_id) / 'quality' /
                                 'propella' / f'dataset-{dataset["id"]}')
                    asset_dir.mkdir(parents=True, exist_ok=True)
                    target = asset_dir / f'imported-{uuid.uuid4().hex}.jsonl.zst'
                    with archive.open(info) as source, target.open('wb') as destination:
                        while chunk := source.read(1024 * 1024):
                            destination.write(chunk)
                    asset_path = str(target)
                numeric = {}
                for name in ('sample_size', 'source_records', 'valid_annotations',
                             'failed_annotations', 'covered_children', 'total_children'):
                    try:
                        numeric[name] = max(0, int(item.get(name, 0)))
                    except (TypeError, ValueError):
                        numeric[name] = 0
                with self.db.connect() as conn:
                    old = conn.execute('''SELECT asset_path FROM quality_results
                        WHERE user_id=? AND dataset_id=? AND recognizer='propella'
                          AND endpoint_group_id=? AND model_name=?''',
                        (user_id, dataset['id'], group_id, model_name)).fetchone()
                    if old and old['asset_path']:
                        old_assets.append(old['asset_path'])
                    conn.execute('''INSERT INTO catalog_quality_results(
                            user_id,dataset_id,recognizer,endpoint_group_id,model_name,result_kind,
                            sample_size,source_records,valid_annotations,failed_annotations,
                            covered_children,total_children,stats_json,asset_path)
                        VALUES(?,?,'propella',?,?,?,?,?,?,?,?,?,?,?)
                        ON CONFLICT(dataset_id,recognizer,endpoint_group_id,model_name)
                        DO UPDATE SET result_kind=excluded.result_kind,
                            sample_size=excluded.sample_size,source_records=excluded.source_records,
                            valid_annotations=excluded.valid_annotations,
                            failed_annotations=excluded.failed_annotations,
                            covered_children=excluded.covered_children,
                            total_children=excluded.total_children,stats_json=excluded.stats_json,
                            asset_path=excluded.asset_path,updated_at=CURRENT_TIMESTAMP''',
                        (user_id, dataset['id'], group_id, model_name, result_kind,
                         numeric['sample_size'], numeric['source_records'],
                         numeric['valid_annotations'], numeric['failed_annotations'],
                         numeric['covered_children'], numeric['total_children'],
                         json.dumps(stats, ensure_ascii=False), asset_path))
                imported += 1
            for old_asset in old_assets:
                try:
                    Path(old_asset).unlink(missing_ok=True)
                except OSError:
                    diagnostic_logger.warning('旧 Propella 导入资产清理失败：%s', old_asset)
        return {'imported': imported, 'skipped': skipped}

    def _process_quality_job(self, job: dict) -> None:
        from .propella_quality import QualityCancelled, annotate_dataset

        started = time.monotonic()
        log_prefix = ('Propella user=%s batch=%s job=%s dataset=%s' %
                      (job['user_id'], job['batch_id'], job['id'], job['dataset_id']))
        last_logged = {'stage': None, 'at': 0.0}
        last_saved = {'stage': None, 'at': 0.0}
        cancelled = _cached_cancel_check(
            lambda: self._quality_job_cancelled(job['id'], job['user_id']))

        def trace(event: str, details: dict) -> None:
            if event == 'failure':
                diagnostic_logger.debug('%s [propella-debug] 代表性标注失败 %s',
                                        log_prefix, details)
            elif event in {'first_valid_response', 'retry_recovered'}:
                diagnostic_logger.debug('%s [propella-debug] %s %s',
                                        log_prefix, event, details)
            elif event == 'early_stop':
                diagnostic_logger.warning('%s [propella-debug] 高失败率提前停止 %s',
                                          log_prefix, details)
            else:
                diagnostic_logger.info('%s [propella-debug] %s %s', log_prefix, event, details)

        def progress(stage: str, values: dict) -> None:
            allowed = {'scanned_records', 'sampled_records', 'annotated_records', 'failed_records'}
            updates = {key: max(0, int(value)) for key, value in values.items() if key in allowed}
            now = time.monotonic()
            if stage != last_saved['stage'] or now - last_saved['at'] >= 1:
                assignments = ['stage=?'] + [f'{key}=?' for key in updates]
                parameters = [stage, *updates.values(), job['id'], job['user_id']]
                with self.db.connect() as conn:
                    conn.execute(f'''UPDATE quality_jobs SET {','.join(assignments)}
                        WHERE id=? AND user_id=? AND status='running' ''', tuple(parameters))
                last_saved.update(stage=stage, at=now)
            if stage != last_logged['stage'] or now - last_logged['at'] >= 30:
                diagnostic_logger.info('%s 任务进度 stage=%s %s elapsed=%.1fs',
                                       log_prefix, stage, updates, now - started)
                last_logged.update(stage=stage, at=now)

        try:
            dataset = self.dataset(job['user_id'], job['dataset_id'])
            diagnostic_logger.info('%s 任务开始 group=%s concurrency=%s sample_limit=%s '
                                   'sampling_method=%s path=%s',
                                   log_prefix, job['endpoint_group_id'], job['llm_concurrency'],
                                   job['sample_limit'], job['sampling_method'], dataset['path'])
            result = annotate_dataset(
                self.db, self.config, job['user_id'], dataset, job['endpoint_group_id'],
                sample_limit=job['sample_limit'], sampling_method=job['sampling_method'],
                concurrency=job['llm_concurrency'],
                progress=progress, trace=trace,
                cancelled=cancelled,
            )
            progress('保存结果与汇总父级', {
                'sampled_records': result['sample_size'],
                'annotated_records': result['valid_annotations'],
                'failed_records': result['failed_annotations'],
            })
            if self._quality_job_cancelled(job['id'], job['user_id']):
                raise QualityCancelled('用户已停止质量识别')
            self._save_propella_result(job, result)
            diagnostic_logger.info('%s 结果已保存 model=%s sampled=%s valid=%s failed=%s '
                                   'retry_attempted=%s retry_recovered=%s retry_failed=%s asset=%s',
                                   log_prefix, result['model_name'], result['sample_size'],
                                   result['valid_annotations'], result['failed_annotations'],
                                   result['retry_attempted'], result['retry_recovered'],
                                   result['retry_failed'],
                                   result['asset_path'])
            status, error = 'done', None
        except (QualityCancelled, ScanCancelled):
            action = self.db.one('SELECT stop_action FROM quality_jobs WHERE id=? AND user_id=?',
                                 (job['id'], job['user_id']))
            status = 'paused' if action and action['stop_action'] == 'pause' else 'terminated'
            error = None
        except Exception as exc:
            action = self.db.one('SELECT stop_action FROM quality_jobs WHERE id=? AND user_id=?',
                                 (job['id'], job['user_id']))
            if action and action['stop_action'] in {'pause', 'terminate'}:
                status = 'paused' if action['stop_action'] == 'pause' else 'terminated'
                error = None
            else:
                status, error = 'failed', str(exc)[:1000]
                diagnostic_logger.exception('Propella 质量识别失败 user=%s job=%s dataset=%s',
                                            job['user_id'], job['id'], job['dataset_id'])
        diagnostic_logger.info('%s 任务结束 status=%s elapsed=%.1fs error=%s',
                               log_prefix, status, time.monotonic() - started, error)
        with self.db.connect() as conn:
            updated = conn.execute('''UPDATE quality_jobs SET status=?,stage=?,error=?,
                    finished_at=CURRENT_TIMESTAMP WHERE id=? AND status='running' ''',
                (status, {'done': '已完成', 'failed': '失败', 'paused': '已暂停',
                          'terminated': '已终止'}[status], error, job['id'])).rowcount
            if updated and status in {'done', 'failed', 'terminated'}:
                conn.execute('''UPDATE quality_batches SET remaining=MAX(0,remaining-1)
                    WHERE id=? AND user_id=?''', (job['batch_id'], job['user_id']))
            if updated and status == 'done':
                conn.execute('DELETE FROM quality_blacklist WHERE user_id=? AND dataset_id=?',
                             (job['user_id'], job['dataset_id']))
            if updated and status == 'failed':
                batch = conn.execute('SELECT auto_blacklist FROM quality_batches WHERE id=?',
                                     (job['batch_id'],)).fetchone()
                if batch and batch['auto_blacklist']:
                    failures = conn.execute('''SELECT COUNT(*) AS n FROM quality_jobs
                        WHERE user_id=? AND dataset_id=? AND status='failed' AND id>(
                            SELECT COALESCE(MAX(id),0) FROM quality_jobs
                            WHERE user_id=? AND dataset_id=? AND status='done')''',
                        (job['user_id'], job['dataset_id'], job['user_id'],
                         job['dataset_id'])).fetchone()['n']
                    if failures >= QUALITY_BLACKLIST_FAILURE_THRESHOLD:
                        conn.execute('''INSERT INTO quality_blacklist(
                            user_id,dataset_id,failure_count,last_error) VALUES(?,?,?,?)
                            ON CONFLICT(user_id,dataset_id) DO UPDATE SET
                            failure_count=excluded.failure_count,last_error=excluded.last_error''',
                            (job['user_id'], job['dataset_id'], failures, error or ''))

    def propella_quality_result(self, user_id: int, dataset_id: int) -> dict | None:
        row = self.db.one('''SELECT r.*,g.name AS group_name FROM quality_results r
            LEFT JOIN endpoint_groups g ON g.id=r.endpoint_group_id AND g.user_id=r.user_id
            WHERE r.user_id=? AND r.dataset_id=? AND r.recognizer='propella'
            ORDER BY r.updated_at DESC,r.id DESC LIMIT 1''', (user_id, dataset_id))
        if not row:
            return None
        result = dict(row)
        result['stats'] = json.loads(result['stats_json'] or '{}')
        return result

    def enqueue_content_recognition(self, user_id: int, group_id: int,
                                    dataset_ids: list[int] | None = None,
                                    *, sampling_method: str = 'file_prefix',
                                    sample_limit: int = 5000,
                                    task_concurrency: int = 1,
                                    skip_recognized: bool = True,
                                    skip_blacklist: bool = True,
                                    auto_blacklist: bool = False,
                                    front: bool = False,
                                    management_access: bool = False,
                                    workflow_id: int | None = None) -> dict:
        self._require_catalog_write(management_access)
        from .content_fields import MAX_SAMPLE, SAMPLING_METHODS
        if sampling_method not in SAMPLING_METHODS:
            raise ValueError('内容识别抽样方法无效')
        if not 1 <= int(sample_limit) <= MAX_SAMPLE:
            raise ValueError(f'每个数据集抽样条数应在 1–{MAX_SAMPLE:,} 之间')
        try:
            requested_tasks = int(task_concurrency)
            valid_tasks = (not isinstance(task_concurrency, bool) and
                           requested_tasks == float(task_concurrency) and
                           1 <= requested_tasks <= self.config.max_llm_concurrency)
        except (TypeError, ValueError, OverflowError):
            valid_tasks = False
        if not valid_tasks:
            raise ValueError(f'任务并发度应在 1–{self.config.max_llm_concurrency} 之间')
        if not any(group['id'] == group_id and group['endpoints']
                   for group in self.endpoint_groups(user_id)):
            raise ValueError('请选择可用的 Endpoint Group')
        targets = self._quality_targets(user_id, dataset_ids)
        if not targets:
            raise ValueError('所选范围没有可直接识别的数据叶子集')
        queued = skipped = active = 0
        with self.db.connect() as conn:
            if conn.execute('''SELECT 1 FROM content_jobs WHERE user_id=? AND workflow_id IS NULL
                AND (status='paused' OR (status='running' AND stop_action IS NOT NULL))
                LIMIT 1''', (user_id,)).fetchone():
                raise ValueError('内容识别正在暂停或终止；请等待状态稳定后再开始新任务')
            if not front and workflow_id is None and conn.execute('''SELECT 1 FROM content_jobs WHERE user_id=? AND workflow_id IS NULL
                AND status IN ('pending','running','paused') LIMIT 1''', (user_id,)).fetchone():
                raise ValueError('已有未结束的内容识别批次，请继续或终止后再开始新批次')
            active_ids = {row['dataset_id'] for row in conn.execute('''SELECT dataset_id
                FROM content_jobs WHERE user_id=? AND status IN ('pending','running','paused')''',
                (user_id,))}
            recognized_ids = ({row['dataset_id'] for row in conn.execute('''
                SELECT r.dataset_id FROM content_results r
                JOIN datasets d ON d.id=r.dataset_id AND d.user_id=r.user_id
                WHERE r.user_id=? AND r.dataset_updated_at=d.updated_at
                  AND r.profile_version>=2''', (user_id,))} if skip_recognized else set())
            blacklisted_ids = ({row['dataset_id'] for row in conn.execute('''
                SELECT dataset_id FROM content_blacklist WHERE user_id=? AND failure_count>=3''',
                (user_id,))} if skip_blacklist else set())
            blacklisted = 0
            pending_rows = []
            for item in targets:
                if item['id'] in active_ids:
                    active += 1
                    continue
                if item['id'] in recognized_ids:
                    skipped += 1
                    continue
                if item['id'] in blacklisted_ids:
                    blacklisted += 1
                    continue
                pending_rows.append((user_id, item['id'], group_id, sampling_method,
                                     int(sample_limit), requested_tasks, int(skip_blacklist),
                                     int(auto_blacklist), int(front), workflow_id))
                queued += 1
            if pending_rows:
                batch_id = conn.execute('INSERT INTO content_batches(user_id) VALUES(?)',
                                        (user_id,)).lastrowid
                conn.executemany('''INSERT INTO content_jobs(user_id,dataset_id,endpoint_group_id,
                    sampling_method,sample_limit,task_concurrency,skip_blacklist,auto_blacklist,
                    priority,workflow_id,batch_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)''',
                    [(*row, batch_id) for row in pending_rows])
        if queued:
            self.db.snapshot()
        return {'batch_id': batch_id if queued else None, 'queued': queued,
                'skipped_recognized': skipped, 'skipped_active': active,
                'skipped_blacklist': blacklisted}

    def content_blacklist_page(self, user_id: int, *, page: int = 1,
                               page_size: int = 20) -> dict:
        page_size = max(1, min(100, int(page_size)))
        total = int(self.db.one('''SELECT COUNT(*) AS n FROM content_blacklist
            WHERE user_id=? AND failure_count>=3''', (user_id,))['n'])
        page_count = max(1, (total + page_size - 1) // page_size)
        page = max(1, min(int(page), page_count))
        rows = self.db.all('''SELECT b.dataset_id,b.failure_count,b.last_error,b.updated_at,
            d.name,d.name_zh,d.path FROM content_blacklist b
            JOIN datasets d ON d.id=b.dataset_id AND d.user_id=b.user_id
            WHERE b.user_id=? AND b.failure_count>=3
            ORDER BY b.updated_at DESC,b.dataset_id LIMIT ? OFFSET ?''',
            (user_id, page_size, (page - 1) * page_size))
        return {'total': total, 'page': page, 'page_count': page_count,
                'rows': [dict(row) for row in rows]}

    def content_job_progress(self, user_id: int, *, page: int = 1,
                             page_size: int = 20, include_jobs: bool = True,
                             statuses: list[str] | None = None) -> dict:
        allowed_statuses = {'pending', 'running', 'paused', 'done', 'failed', 'terminated'}
        selected_statuses = set(statuses or [])
        if selected_statuses - allowed_statuses:
            raise ValueError('内容识别任务状态筛选无效')
        page_size = max(1, min(100, int(page_size)))
        total = int(self.db.one('SELECT COUNT(*) AS n FROM content_jobs WHERE user_id=? AND workflow_id IS NULL',
                                (user_id,))['n'])
        counts = {row['status']: row['n'] for row in self.db.all('''SELECT status,COUNT(*) AS n
            FROM content_jobs WHERE user_id=? AND workflow_id IS NULL GROUP BY status''', (user_id,))}
        filtered_total = (sum(counts.get(status, 0) for status in selected_statuses)
                          if selected_statuses else total)
        page_count = max(1, (filtered_total + page_size - 1) // page_size)
        page = max(1, min(page_count, int(page)))
        status_clause = ''
        parameters: list = [user_id]
        if selected_statuses:
            status_clause = f" AND j.status IN ({','.join('?' for _ in selected_statuses)})"
            parameters.extend(sorted(selected_statuses))
        rows = self.db.all(f'''SELECT j.id,j.dataset_id,j.status,j.stage,j.sampling_method,
            j.sample_limit,j.task_concurrency,j.scanned_records,j.sampled_records,j.error,j.created_at,
            d.name,d.name_zh,d.path FROM content_jobs j
            JOIN datasets d ON d.id=j.dataset_id AND d.user_id=j.user_id
            WHERE j.user_id=? AND j.workflow_id IS NULL{status_clause}
            ORDER BY j.id DESC LIMIT ? OFFSET ?''',
            (*parameters, page_size, (page - 1) * page_size)) if include_jobs else []
        requests = {row['stop_action']: row['n'] for row in self.db.all('''
            SELECT stop_action,COUNT(*) AS n FROM content_jobs
            WHERE user_id=? AND workflow_id IS NULL AND status='running' AND stop_action IS NOT NULL
            GROUP BY stop_action''', (user_id,))}
        return {'jobs': [dict(row) for row in rows], 'total': total, 'page': page,
                'page_size': page_size, 'page_count': page_count,
                'filtered_total': filtered_total, 'counts': counts,
                'pause_requested': requests.get('pause', 0),
                'terminate_requested': requests.get('terminate', 0)}

    def pause_content_recognition(self, user_id: int) -> int:
        with self.db.connect() as conn:
            waiting = conn.execute('''UPDATE content_jobs SET status='paused',stage='已暂停',
                cancel_requested=1,stop_action='pause',finished_at=CURRENT_TIMESTAMP
                WHERE user_id=? AND workflow_id IS NULL AND status='pending' ''', (user_id,)).rowcount
            running = conn.execute('''UPDATE content_jobs SET cancel_requested=1,
                stop_action='pause',stage='等待暂停'
                WHERE user_id=? AND workflow_id IS NULL AND status='running' AND cancel_requested=0''',
                (user_id,)).rowcount
        if waiting or running:
            self.db.snapshot()
        return waiting + running

    def resume_content_recognition(self, user_id: int) -> int:
        with self.db.connect() as conn:
            resumed = conn.execute('''UPDATE content_jobs SET status='pending',stage='等待继续执行',
                cancel_requested=0,stop_action=NULL,error=NULL,started_at=NULL,finished_at=NULL,
                scanned_records=0,sampled_records=0 WHERE user_id=? AND workflow_id IS NULL AND status='paused' ''',
                (user_id,)).rowcount
        if resumed:
            self.db.snapshot()
        return resumed

    def terminate_content_recognition(self, user_id: int) -> int:
        with self.db.connect() as conn:
            waiting = conn.execute('''UPDATE content_jobs SET status='terminated',stage='已终止',
                cancel_requested=1,stop_action='terminate',finished_at=CURRENT_TIMESTAMP
                WHERE user_id=? AND workflow_id IS NULL AND status IN ('pending','paused')''',
                (user_id,)).rowcount
            running = conn.execute('''UPDATE content_jobs SET cancel_requested=1,
                stop_action='terminate',stage='等待终止'
                WHERE user_id=? AND workflow_id IS NULL AND status='running'
                  AND (stop_action IS NULL OR stop_action!='terminate')''',
                (user_id,)).rowcount
        if waiting or running:
            self.db.snapshot()
        return waiting + running

    def recover_interrupted_content_jobs(self) -> int:
        with self.db.connect() as conn:
            terminated = conn.execute('''UPDATE content_jobs SET status='terminated',
                stage='已终止',finished_at=CURRENT_TIMESTAMP
                WHERE status='running' AND (stop_action='terminate'
                  OR (cancel_requested=1 AND COALESCE(stop_action,'')!='pause'))''').rowcount
            paused = conn.execute('''UPDATE content_jobs SET status='paused',stage='已暂停',
                finished_at=CURRENT_TIMESTAMP
                WHERE status='running' AND stop_action='pause' ''').rowcount
            retry = conn.execute('''UPDATE content_jobs SET status='pending',stage='等待重试',
                cancel_requested=0,stop_action=NULL,started_at=NULL,finished_at=NULL
                WHERE status='running' AND cancel_requested=0 AND stop_action IS NULL''').rowcount
        return terminated + paused + retry

    def dispatch_content_jobs(self) -> int:
        with self._job_lock:
            self._content_active = {future: user_id for future, user_id in
                                    self._content_active.items() if not future.done()}
            launched = 0
            while len(self._content_active) < self.config.max_llm_concurrency:
                with self.db.connect() as conn:
                    row = conn.execute('''SELECT j.* FROM content_jobs j
                        WHERE j.status='pending' AND (
                            SELECT COUNT(*) FROM content_jobs running
                            WHERE running.user_id=j.user_id AND running.status='running'
                              AND COALESCE(running.workflow_id,0)=COALESCE(j.workflow_id,0)
                        ) < j.task_concurrency
                        AND (NOT EXISTS (SELECT 1 FROM content_jobs running
                             WHERE running.user_id=j.user_id AND running.status='running'
                               AND COALESCE(running.workflow_id,0)=COALESCE(j.workflow_id,0))
                             OR EXISTS (SELECT 1 FROM content_jobs running
                             WHERE running.user_id=j.user_id AND running.status='running'
                               AND COALESCE(running.workflow_id,0)=COALESCE(j.workflow_id,0)
                               AND COALESCE(running.batch_id,-running.id)=COALESCE(j.batch_id,-j.id)
                               AND NOT EXISTS (SELECT 1 FROM content_jobs urgent
                                   WHERE urgent.user_id=j.user_id AND urgent.status='pending'
                                     AND COALESCE(urgent.workflow_id,0)=COALESCE(j.workflow_id,0)
                                     AND urgent.priority>j.priority)))
                        ORDER BY j.priority DESC,
                            CASE WHEN j.priority>0 THEN -j.id ELSE j.id END LIMIT 1''').fetchone()
                    if not row:
                        break
                    job = dict(row)
                    conn.execute('''UPDATE content_jobs SET status='running',stage='抽样规划',
                        started_at=CURRENT_TIMESTAMP,error=NULL WHERE id=?''', (job['id'],))
                future = self._content_executor.submit(self._process_content_job, job)
                self._content_active[future] = job['user_id']
                launched += 1
            return launched

    def _process_content_job(self, job: dict) -> None:
        from .content_fields import ContentCancelled, recognize_fields
        user_id, job_id = job['user_id'], job['id']
        started = time.monotonic()
        log_prefix = f"内容识别 user={user_id} job={job_id} dataset={job['dataset_id']}"
        last_logged = {'stage': None, 'at': 0.0}
        last_saved = {'stage': None, 'at': 0.0}

        def read_cancel_state() -> bool:
            row = self.db.one('SELECT cancel_requested FROM content_jobs WHERE id=? AND user_id=?',
                              (job_id, user_id))
            return row is None or bool(row['cancel_requested'])

        cancelled = _cached_cancel_check(read_cancel_state)

        def progress(stage: str, scanned: int, sampled: int) -> None:
            now = time.monotonic()
            if stage != last_saved['stage'] or now - last_saved['at'] >= 1:
                with self.db.connect() as conn:
                    conn.execute('''UPDATE content_jobs SET stage=?,scanned_records=?,sampled_records=?
                        WHERE id=? AND user_id=? AND status='running' AND cancel_requested=0''',
                        (stage, scanned, sampled, job_id, user_id))
                last_saved.update(stage=stage, at=now)
            if stage != last_logged['stage'] or now - last_logged['at'] >= 30:
                diagnostic_logger.info('%s 任务进度 stage=%s scanned=%s sampled=%s elapsed=%.1fs',
                                       log_prefix, stage, scanned, sampled, now - started)
                last_logged.update(stage=stage, at=now)

        try:
            dataset = self.dataset(user_id, job['dataset_id'])
            diagnostic_logger.info('%s 任务开始 group=%s task_concurrency=%s '
                                   'endpoint_concurrency=1 sampling_method=%s sample_limit=%s path=%s',
                                   log_prefix, job['endpoint_group_id'], job['task_concurrency'],
                                   job['sampling_method'], job['sample_limit'], dataset['path'])
            result = recognize_fields(self.db, self.config, user_id, dataset,
                                      job['endpoint_group_id'], job['sampling_method'],
                                      job['sample_limit'], progress, cancelled)
            with self.db.connect() as conn:
                conn.execute('BEGIN IMMEDIATE')
                state = conn.execute('SELECT cancel_requested FROM content_jobs WHERE id=?',
                                     (job_id,)).fetchone()
                if not state or state['cancel_requested']:
                    raise ContentCancelled('用户已停止内容识别')
                result_id = conn.execute('''INSERT INTO catalog_content_results(user_id,dataset_id,job_id,
                    sampling_method,sample_limit,sample_size,scanned_records,file_count,field_count,
                    model_name,summary_json,dataset_updated_at,profile_version)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                    (user_id, job['dataset_id'], job_id, result['sampling_method'],
                     result['sample_limit'], result['sample_size'], result['scanned_records'],
                     result['file_count'], result['field_count'], result['model_name'],
                     json.dumps(result['summary'], ensure_ascii=False),
                     result['dataset_updated_at'], 2)).lastrowid
                conn.executemany('''INSERT INTO catalog_content_dimensions(result_id,user_id,field_path,
                        display_name,role,value_type,chart_type,transform,coverage,distinct_count,
                        sql_text,explanation,stats_json,priority) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                    [(result_id, user_id, dimension['field_path'], dimension['display_name'],
                      dimension['role'], dimension['value_type'], dimension['chart_type'],
                      dimension['transform'], dimension['coverage'], dimension['distinct_count'],
                      dimension['sql_text'], dimension['explanation'],
                      json.dumps(dimension['stats'], ensure_ascii=False), dimension['priority'])
                     for dimension in result['dimensions']])
                conn.execute('''UPDATE content_jobs SET status='done',stage='已完成',
                    scanned_records=?,sampled_records=?,finished_at=CURRENT_TIMESTAMP
                    WHERE id=? AND status='running' ''',
                    (result['scanned_records'], result['sample_size'], job_id))
                conn.execute('DELETE FROM content_blacklist WHERE user_id=? AND dataset_id=?',
                             (user_id, job['dataset_id']))
            diagnostic_logger.info('%s 结果已保存 model=%s sampled=%s scanned=%s files=%s '
                                   'fields=%s dimensions=%s result=%s',
                                   log_prefix, result['model_name'], result['sample_size'],
                                   result['scanned_records'], result['file_count'],
                                   result['field_count'], len(result['dimensions']), result_id)
            try:
                self._aggregate_content_ancestors(user_id, job['dataset_id'])
            except Exception:
                diagnostic_logger.exception('%s 父级内容画像汇总失败', log_prefix)
            diagnostic_logger.info('%s 任务结束 status=done elapsed=%.1fs',
                                   log_prefix, time.monotonic() - started)
            return
        except ContentCancelled:
            state = self.db.one('SELECT stop_action FROM content_jobs WHERE id=?', (job_id,))
            status = 'paused' if state and state['stop_action'] == 'pause' else 'terminated'
            error = None
        except Exception as exc:
            state = self.db.one('SELECT stop_action FROM content_jobs WHERE id=?', (job_id,))
            status = ('paused' if state['stop_action'] == 'pause' else 'terminated') if state and state['stop_action'] else 'failed'
            error = None if status != 'failed' else str(exc)[:1000]
            if status == 'failed':
                diagnostic_logger.exception('字段内容识别失败 user=%s job=%s', user_id, job_id)
        newly_blacklisted = False
        with self.db.connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            latest = conn.execute('''SELECT stop_action FROM content_jobs
                WHERE id=? AND user_id=? AND status='running' ''',
                (job_id, user_id)).fetchone()
            if latest and latest['stop_action'] == 'terminate':
                status, error = 'terminated', None
            elif latest and latest['stop_action'] == 'pause':
                status, error = 'paused', None
            updated = conn.execute('''UPDATE content_jobs SET status=?,stage=?,error=?,finished_at=CURRENT_TIMESTAMP
                WHERE id=? AND status='running' ''',
                (status, {'paused': '已暂停', 'terminated': '已终止', 'failed': '失败'}[status],
                 error, job_id)).rowcount
            if updated and status == 'failed' and job.get('auto_blacklist'):
                conn.execute('''INSERT INTO content_blacklist(user_id,dataset_id,failure_count,last_error)
                    VALUES(?,?,1,?) ON CONFLICT(user_id,dataset_id) DO UPDATE SET
                    failure_count=failure_count+1,last_error=excluded.last_error,
                    updated_at=CURRENT_TIMESTAMP''', (user_id, job['dataset_id'], error or ''))
                count = conn.execute('''SELECT failure_count FROM content_blacklist
                    WHERE user_id=? AND dataset_id=?''', (user_id, job['dataset_id'])).fetchone()[0]
                newly_blacklisted = count == 3
        if newly_blacklisted:
            diagnostic_logger.warning('%s 连续失败 3 次，已加入内容识别黑名单', log_prefix)
            self.db.snapshot()
        diagnostic_logger.info('%s 任务结束 status=%s elapsed=%.1fs error=%s',
                               log_prefix, status, time.monotonic() - started, error)

    def _aggregate_content_ancestors(self, user_id: int, dataset_id: int) -> None:
        current = self.db.one('SELECT parent_id FROM datasets WHERE id=? AND user_id=?',
                              (dataset_id, user_id))
        parent_id = current['parent_id'] if current else None
        while parent_id:
            with self.db.connect() as conn:
                conn.execute('BEGIN IMMEDIATE')
                parent = conn.execute('SELECT parent_id,updated_at FROM datasets WHERE id=? AND user_id=?',
                                      (parent_id, user_id)).fetchone()
                if not parent:
                    break
                total_children = conn.execute('''SELECT COUNT(*) FROM datasets
                    WHERE user_id=? AND parent_id=? AND status='active' ''',
                    (user_id, parent_id)).fetchone()[0]
                children = conn.execute('''SELECT r.* FROM content_results r
                    JOIN datasets d ON d.id=r.dataset_id AND d.user_id=r.user_id
                    WHERE r.user_id=? AND d.parent_id=? AND d.status='active'
                      AND r.profile_version>=2
                      AND r.id=(SELECT MAX(x.id) FROM content_results x
                                WHERE x.user_id=r.user_id AND x.dataset_id=r.dataset_id)''',
                    (user_id, parent_id)).fetchall()
                if children:
                    from collections import Counter
                    grouped: dict[tuple[str, str], dict] = {}
                    for child in children:
                        dimensions = conn.execute('''SELECT * FROM content_dimensions
                            WHERE user_id=? AND result_id=?''', (user_id, child['id'])).fetchall()
                        for dimension in dimensions:
                            key = (dimension['field_path'], dimension['transform'])
                            entry = grouped.setdefault(key, {
                                'template': dimension, 'values': Counter(), 'sample_size': 0,
                                'covered': 0, 'distinct_count': 0})
                            stats = json.loads(dimension['stats_json'] or '{}')
                            entry['values'].update({str(value['name']): int(value['count'])
                                for value in stats.get('values', [])})
                            entry['sample_size'] += child['sample_size']
                            entry['covered'] += dimension['coverage'] * child['sample_size']
                            entry['distinct_count'] += dimension['distinct_count']
                    summary = {'aggregate': True, 'covered_children': len(children),
                               'total_children': total_children, 'fields': [],
                               'aggregation_note': '合并各子数据集抽样结果的 Top 20 取值；未列出的取值不计入图表'}
                    result_id = conn.execute('''INSERT INTO catalog_content_results(
                        user_id,dataset_id,job_id,sampling_method,sample_limit,sample_size,
                        scanned_records,file_count,field_count,model_name,summary_json,
                        dataset_updated_at,profile_version)
                        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,2)''',
                        (user_id, parent_id, children[-1]['job_id'], 'aggregate',
                         sum(row['sample_limit'] for row in children),
                         sum(row['sample_size'] for row in children),
                         sum(row['scanned_records'] for row in children),
                         sum(row['file_count'] for row in children), len(grouped),
                         '子级汇总', json.dumps(summary, ensure_ascii=False), parent['updated_at'])).lastrowid
                    for (field_path, transform), entry in grouped.items():
                        template = entry['template']
                        values = [{'name': name, 'count': count} for name, count in
                                  entry['values'].most_common(20)]
                        conn.execute('''INSERT INTO catalog_content_dimensions(result_id,user_id,
                            field_path,display_name,role,value_type,chart_type,transform,coverage,
                            distinct_count,sql_text,explanation,stats_json,priority)
                            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                            (result_id, user_id, field_path, template['display_name'],
                             template['role'], template['value_type'], template['chart_type'], transform,
                             entry['covered'] / max(1, entry['sample_size']),
                             entry['distinct_count'], '', '子级抽样统计合并；不同值数量为各子级之和，可能重复',
                             json.dumps({'values': values, 'sql_source': 'children_aggregate',
                                         'sample_size': entry['sample_size'], 'top_k': 20},
                                        ensure_ascii=False), template['priority']))
                    conn.execute('''DELETE FROM catalog_content_results WHERE user_id=? AND dataset_id=?
                        AND id!=? AND json_extract(summary_json,'$.aggregate')=1''',
                        (user_id, parent_id, result_id))
            parent_id = parent['parent_id']

    def content_result_overview(self, user_id: int, dataset_id: int) -> dict | None:
        row = self.db.one('''SELECT r.id,r.sampling_method,r.sample_limit,r.sample_size,
            r.scanned_records,r.file_count,r.field_count,r.model_name,r.created_at,
            r.dataset_updated_at,r.profile_version,r.summary_json,d.updated_at AS current_updated_at,
            (SELECT COUNT(*) FROM content_dimensions x WHERE x.result_id=r.id AND x.user_id=r.user_id)
                AS dimension_count
            FROM content_results r JOIN datasets d ON d.id=r.dataset_id AND d.user_id=r.user_id
            WHERE r.user_id=? AND r.dataset_id=? ORDER BY r.id DESC LIMIT 1''',
            (user_id, dataset_id))
        if not row:
            return None
        result = dict(row)
        summary = json.loads(result.pop('summary_json') or '{}')
        result.update(aggregate=bool(summary.get('aggregate')),
                      covered_children=summary.get('covered_children'),
                      total_children=summary.get('total_children'))
        return result

    def content_dimensions_page(self, user_id: int, result_id: int,
                                *, offset: int = 0, limit: int = 6) -> list[dict]:
        limit = max(1, min(20, int(limit)))
        rows = self.db.all('''SELECT x.id,x.field_path,x.display_name,x.role,x.value_type,
            x.chart_type,x.transform,x.coverage,x.distinct_count,x.explanation,x.stats_json
            FROM content_dimensions x JOIN content_results r ON r.id=x.result_id
            WHERE x.user_id=? AND x.result_id=? AND r.user_id=?
            ORDER BY x.priority DESC,x.id LIMIT ? OFFSET ?''',
            (user_id, result_id, user_id, limit, max(0, int(offset))))
        return [{**dict(row), 'stats': json.loads(row['stats_json'])} for row in rows]

    def content_field_profile(self, user_id: int, result_id: int) -> list[dict]:
        row = self.db.one('''SELECT summary_json FROM content_results
            WHERE user_id=? AND id=?''', (user_id, result_id))
        if not row:
            return []
        return json.loads(row['summary_json'] or '{}').get('fields', [])[:120]

    def dataset(self, user_id: int, dataset_id: int):
        row = self.db.one('SELECT * FROM datasets WHERE user_id=? AND id=?', (user_id, dataset_id))
        if not row:
            raise ValueError('数据集不存在')
        return dict(row)

    def invalid_datasets(self, user_id: int) -> list[dict]:
        rows = self.db.all('SELECT id,name,path,level,status FROM datasets WHERE user_id=? ORDER BY path',
                           (user_id,))
        return [dict(row) for row in rows if not Path(row['path']).is_dir()]

    def resolve_invalid_datasets(self, user_id: int, replacements: dict[int, str], *,
                                 management_access: bool = False) -> dict:
        self._require_catalog_write(management_access)
        invalid = {item['id']: item for item in self.invalid_datasets(user_id)}
        moves: dict[int, tuple[str, int, list[str], str | None]] = {}
        deletes: list[int] = []
        for raw_id, raw_path in replacements.items():
            dataset_id = int(raw_id)
            item = invalid.get(dataset_id)
            if not item:
                raise ValueError(f'数据集 {dataset_id} 已不再失效，请重新打开列表')
            new_path = raw_path.strip()
            if not new_path:
                deletes.append(dataset_id)
                continue
            target = self.resolve_user_path(user_id, new_path)
            if not target.is_dir():
                raise ValueError(f'新路径不是可访问目录：{target}')
            roots = self.roots(user_id)
            root = next((root for root in roots if is_under(target, Path(root['path']))), None)
            if not root:
                raise ValueError(f'新路径不在数据根目录内：{target}')
            original = self.dataset(user_id, dataset_id)
            old_path = Path(original['path'])
            samples = []
            for source in json.loads(original['sample_paths'] or '[]'):
                source_path = Path(source)
                if is_under(source_path, old_path):
                    mapped = target / source_path.relative_to(old_path)
                    if mapped.is_file():
                        samples.append(str(mapped))
            readme = None
            if original['readme_path']:
                source_path = Path(original['readme_path'])
                if is_under(source_path, old_path):
                    mapped = target / source_path.relative_to(old_path)
                    if mapped.is_file():
                        readme = str(mapped)
            moves[dataset_id] = (str(target), root['id'], samples, readme)
        new_paths = [move[0] for move in moves.values()]
        if len(set(new_paths)) != len(new_paths):
            raise ValueError('多个数据集不能迁移到同一个路径')
        for dataset_id, (path, _, _, _) in moves.items():
            occupied = self.db.one('SELECT id FROM datasets WHERE user_id=? AND path=?', (user_id, path))
            if occupied and occupied['id'] != dataset_id:
                raise ValueError(f'新路径已经注册为数据集：{path}')
        with self.db.connect() as conn:
            for dataset_id, (path, root_id, samples, readme) in moves.items():
                old_path = invalid[dataset_id]['path']
                conn.execute('''UPDATE datasets SET path=?,root_id=?,status='active',sample_paths=?,
                                readme_path=?,directory_created_at=NULL,directory_creation_checked_at=NULL,
                                updated_at=CURRENT_TIMESTAMP WHERE id=? AND user_id=?''',
                             (path, root_id, json.dumps(samples), readme, dataset_id, user_id))
                conn.execute("UPDATE OR IGNORE group_items SET path=? WHERE path=? AND item_kind='dataset'",
                             (path, old_path))
                conn.execute("DELETE FROM group_items WHERE path=? AND item_kind='dataset'",
                             (old_path,))
            for dataset_id in deletes:
                conn.execute("DELETE FROM group_items WHERE path=? AND item_kind='dataset'",
                             (invalid[dataset_id]['path'],))
                conn.execute('DELETE FROM datasets WHERE id=? AND user_id=?', (dataset_id, user_id))
            remaining = conn.execute('SELECT id,path FROM catalog_datasets ORDER BY LENGTH(path)').fetchall()
            path_index = {Path(row['path']): row['id'] for row in remaining}
            levels: dict[int, int] = {}
            for row in remaining:
                path = Path(row['path'])
                ancestor = next((parent for parent in path.parents
                                 if parent in path_index), None)
                parent_id = path_index[ancestor] if ancestor else None
                level = min(4, levels[parent_id] + 1) if parent_id else 1
                levels[row['id']] = level
                conn.execute('UPDATE catalog_datasets SET parent_id=?,level=? WHERE id=?',
                             (parent_id, level, row['id']))
        return {'moved': len(moves), 'deleted': len(deletes)}

    def is_favorite(self, user_id: int, dataset_id: int) -> bool:
        return bool(self.db.one('SELECT 1 FROM favorites WHERE user_id=? AND dataset_id=?', (user_id, dataset_id)))

    def toggle_favorite(self, user_id: int, dataset_id: int) -> bool:
        self.dataset(user_id, dataset_id)
        with self.db.connect() as conn:
            exists = conn.execute('SELECT 1 FROM favorites WHERE user_id=? AND dataset_id=?', (user_id, dataset_id)).fetchone()
            if exists:
                conn.execute('DELETE FROM favorites WHERE user_id=? AND dataset_id=?', (user_id, dataset_id))
                return False
            conn.execute('INSERT INTO favorites(user_id,dataset_id) VALUES(?,?)', (user_id, dataset_id))
            return True

    def dashboard(self, user_id: int, level: int = 1) -> dict:
        if level not in (1, 2, 3, 4):
            raise ValueError('数据集层级必须为 L1–L4')
        level_counts = {row['level']: row['n'] for row in self.db.cached_all(
            "SELECT level,COUNT(*) AS n FROM datasets WHERE user_id=? AND status='active' GROUP BY level",
            (user_id,))}
        totals = self.db.cached_one('''SELECT COUNT(*) AS dataset_count,
            COALESCE(SUM(total_bytes),0) AS total_bytes,
            COALESCE(SUM(file_count),0) AS file_count,
            SUM(CASE WHEN metadata_updated_at IS NOT NULL THEN 1 ELSE 0 END) AS metadata_count
            FROM datasets WHERE user_id=? AND status='active' AND level=?''', (user_id, level))
        formats: dict[str, int] = {}
        for item in self.db.cached_all("SELECT formats FROM datasets WHERE user_id=? AND status='active' AND level=?",
                                (user_id, level)):
            for fmt in json.loads(item['formats'] or '[]'):
                formats[fmt] = formats.get(fmt, 0) + 1
        return {
            'dataset_count': totals['dataset_count'], 'root_dataset_count': totals['dataset_count'],
            'total_bytes': totals['total_bytes'],
            'file_count': totals['file_count'],
            'formats': formats,
            'metadata_count': totals['metadata_count'] or 0,
            'by_level': {current: level_counts.get(current, 0) for current in range(1, 5)},
            'pending_jobs': self.db.one('''SELECT COUNT(*) AS n FROM metadata_jobs AS job
                JOIN datasets AS dataset ON dataset.id=job.dataset_id AND dataset.user_id=job.user_id
                WHERE job.user_id=? AND dataset.level=? AND dataset.status='active'
                AND job.status IN ('pending','running')''', (user_id, level))['n'],
        }

    def enqueue_metadata(self, user_id: int, dataset_ids: list[int] | None = None,
                         force: bool = False, keep_snapshot: bool = False,
                         group_id: int | None = None,
                         concurrency: int | None = None,
                         management_access: bool = False,
                         workflow_id: int | None = None) -> int:
        self._require_catalog_write(management_access)
        settings = self.settings(user_id)
        if group_id and not any(group['id'] == group_id for group in self.endpoint_groups(user_id)):
            raise ValueError('元数据 Endpoint Group 不存在')
        if not group_id and not settings['metadata_llm_group_id'] and not ((settings['vllm_endpoint'] or self.config.vllm_endpoint)
                                                       and (settings['vllm_model'] or self.config.vllm_model)):
            raise ValueError('请先在“配置”中创建 Group，并在“元数据生成”中选用')
        group_id = group_id or settings['metadata_llm_group_id']
        concurrency = settings['metadata_llm_concurrency'] if concurrency is None else int(concurrency)
        items = self.datasets(user_id)
        if dataset_ids is not None:
            wanted = set(dataset_ids)
            items = [item for item in items if item['id'] in wanted]
        if not force:
            items = [item for item in items if not item['metadata_updated_at']
                     and not (item['description'] and item['tags_json'] != '{}')]
        with self.db.connect() as conn:
            if workflow_id is None and conn.execute("""SELECT 1 FROM metadata_jobs WHERE user_id=? AND workflow_id IS NULL
                    AND status IN ('pending','running','paused') LIMIT 1""", (user_id,)).fetchone():
                raise ValueError('已有未结束的元数据批次，请继续或终止后再开始新批次')
            active_ids = {row['dataset_id'] for row in conn.execute('''SELECT dataset_id
                FROM metadata_jobs WHERE user_id=? AND status IN ('pending','running','paused')''',
                (user_id,))}
            queued = [item for item in items if item['id'] not in active_ids]
            if not queued:
                return 0
            batch_id = conn.execute('INSERT INTO metadata_batches(user_id,total,remaining) VALUES(?,?,?)',
                                    (user_id, len(queued), len(queued))).lastrowid
            conn.executemany('''INSERT INTO metadata_jobs(user_id,dataset_id,force,keep_snapshot,batch_id,
                llm_group_id,llm_concurrency,workflow_id) VALUES(?,?,?,?,?,?,?,?)''',
                [(user_id, item['id'], int(force), int(keep_snapshot), batch_id,
                  group_id, concurrency, workflow_id) for item in queued])
            jobs = {row['dataset_id']: row['id'] for row in conn.execute(
                'SELECT id,dataset_id FROM metadata_jobs WHERE user_id=? AND batch_id=?',
                (user_id, batch_id))}
            conn.executemany('''INSERT INTO metadata_job_logs(user_id,job_id,level,message)
                VALUES(?,?,?,?)''',
                [(user_id, jobs[item['id']], 'info',
                  f'任务已入队：{item["name"]} · Group {group_id or "旧配置"}') for item in queued])
        return len(queued)

    def _record_metadata_report_if_complete(self, user_id: int, batch_id: int | None) -> None:
        if not batch_id:
            return
        with self.db.connect() as conn:
            batch = conn.execute('SELECT id,total,remaining,created_at FROM metadata_batches '
                                 'WHERE id=? AND user_id=?', (batch_id, user_id)).fetchone()
            if not batch or batch['remaining'] or not batch['total']:
                return
            counts = {row['status']: row['n'] for row in conn.execute('''
                SELECT status,COUNT(*) AS n FROM metadata_jobs
                WHERE user_id=? AND batch_id=? GROUP BY status''', (user_id, batch_id))}
            if sum(counts.values()) != batch['total']:
                return
            done = counts.get('done', 0)
            failed = counts.get('failed', 0)
            terminated = counts.get('terminated', 0)
            status = ('done' if done == batch['total'] else 'terminated' if terminated == batch['total']
                      else 'partial' if done else 'error')
            failures = [dict(row) for row in conn.execute('''SELECT j.id AS job_id,j.error,
                COALESCE(d.name,'已删除数据集') AS dataset_name,
                COALESCE(d.path,'') AS dataset_path
                FROM metadata_jobs j LEFT JOIN datasets d ON d.id=j.dataset_id AND d.user_id=j.user_id
                WHERE j.user_id=? AND j.batch_id=? AND j.status='failed'
                ORDER BY j.id LIMIT 20''', (user_id, batch_id))]
            payload = {'batch_id': batch_id, 'started_at': batch['created_at'],
                       'status': status, 'total': batch['total'], 'recognized_datasets': done,
                       'done': done, 'failed': failed, 'terminated': terminated,
                       'failures': failures}
            conn.execute('''INSERT OR IGNORE INTO metadata_reports(user_id,batch_id,payload_json)
                            VALUES(?,?,?)''',
                         (user_id, batch_id, json.dumps(payload, ensure_ascii=False)))

    def metadata_progress(self, user_id: int) -> dict:
        batch = self.db.one('''SELECT b.* FROM metadata_batches b WHERE b.user_id=?
            AND EXISTS (SELECT 1 FROM metadata_jobs j WHERE j.batch_id=b.id
                        AND j.workflow_id IS NULL) ORDER BY b.id DESC LIMIT 1''',
                            (user_id,))
        if not batch:
            counts = {row['status']: row['n'] for row in self.db.all(
                "SELECT status,COUNT(*) AS n FROM metadata_jobs WHERE user_id=? AND workflow_id IS NULL AND status IN ('pending','running') GROUP BY status",
                (user_id,))}
            return {'total': sum(counts.values()), 'done': 0, 'failed': 0,
                    'running': counts.get('running', 0), 'pending': counts.get('pending', 0),
                    'paused': 0, 'terminated': 0, 'active': sum(counts.values()),
                    'resumable': self._resumable_metadata_count(user_id),
                    'paused_control': bool(self.settings(user_id)['metadata_paused'])}
        counts = {row['status']: row['n'] for row in self.db.all(
            'SELECT status,COUNT(*) AS n FROM metadata_jobs WHERE user_id=? AND batch_id=? GROUP BY status',
            (user_id, batch['id']))}
        failures = [dict(row) for row in self.db.all('''SELECT d.name AS dataset_name,j.error
                    FROM metadata_jobs j JOIN datasets d ON d.id=j.dataset_id AND d.user_id=j.user_id
                    WHERE j.user_id=? AND j.batch_id=? AND j.status='failed'
                    ORDER BY j.id DESC LIMIT 3''', (user_id, batch['id']))]
        return {'batch_id': batch['id'], 'total': batch['total'],
                **{name: counts.get(name, 0) for name in ('done', 'failed', 'running', 'pending', 'paused', 'terminated')},
                'active': self.db.one("SELECT COUNT(*) AS n FROM metadata_jobs WHERE user_id=? AND workflow_id IS NULL AND status IN ('pending','running')",
                                      (user_id,))['n'],
                'resumable': self._resumable_metadata_count(user_id),
                'paused_control': bool(self.settings(user_id)['metadata_paused']),
                'failures': failures}

    def metadata_batch_failures(self, user_id: int, batch_id: int, *,
                                before_job_id: int | None = None, offset: int = 0,
                                limit: int = 20) -> dict:
        """Read one page of failed jobs for a user's metadata batch."""
        page_size = max(1, min(int(limit), 200))
        parameters: list[object] = [user_id, batch_id]
        cursor_filter = ''
        page_offset = max(0, int(offset)) if before_job_id is None else 0
        if before_job_id is not None:
            cursor_filter = ' AND j.id<?'
            parameters.append(int(before_job_id))
        parameters.extend((page_size + 1, page_offset))
        rows = [dict(row) for row in self.db.all('''SELECT j.id AS job_id,j.dataset_id,
                    d.name AS dataset_name,d.path AS dataset_path,j.error,j.finished_at
                FROM metadata_jobs j JOIN datasets d
                  ON d.id=j.dataset_id AND d.user_id=j.user_id
                WHERE j.user_id=? AND j.batch_id=? AND j.status='failed' ''' + cursor_filter +
                ' ORDER BY j.id DESC LIMIT ? OFFSET ?', tuple(parameters))]
        return {'items': rows[:page_size], 'has_more': len(rows) > page_size,
                'has_previous': page_offset > 0, 'offset': page_offset}

    def metadata_failure_history(self, user_id: int, *,
                                 before_batch_id: int | None = None,
                                 offset_batches: int = 0, limit_batches: int = 5,
                                 failure_limit: int = 20) -> dict:
        """List failed batches across repeated runs, newest first, tenant-scoped."""
        page_size = max(1, min(int(limit_batches), 20))
        parameters: list[object] = [user_id]
        cursor_filter = ''
        page_offset = max(0, int(offset_batches)) if before_batch_id is None else 0
        if before_batch_id is not None:
            cursor_filter = ' AND b.id<?'
            parameters.append(int(before_batch_id))
        parameters.extend((page_size + 1, page_offset))
        batches = [dict(row) for row in self.db.all('''SELECT b.id AS batch_id,b.created_at,
                    b.total,COUNT(j.id) AS failed_count
                FROM metadata_batches b JOIN metadata_jobs j
                  ON j.batch_id=b.id AND j.user_id=b.user_id AND j.status='failed'
                WHERE b.user_id=? ''' + cursor_filter + ''' GROUP BY b.id
                ORDER BY b.id DESC LIMIT ? OFFSET ?''', tuple(parameters))]
        selected = batches[:page_size]
        for batch in selected:
            details = self.metadata_batch_failures(
                user_id, batch['batch_id'], limit=failure_limit)
            batch['failures'] = details['items']
            batch['has_more_failures'] = details['has_more']
        return {'batches': selected, 'has_more_batches': len(batches) > page_size,
                'has_previous_batches': page_offset > 0, 'offset_batches': page_offset}

    def metadata_job_logs(self, user_id: int, batch_id: int | None, *,
                          after_id: int = 0, limit: int = 200) -> list[dict]:
        """Read incremental logs for one of this user's metadata batches."""
        if not batch_id:
            return []
        rows = self.db.all('''SELECT l.id,l.job_id,l.level,l.message,l.created_at,
                                    COALESCE(d.name,'已删除数据集') AS dataset_name
                             FROM metadata_job_logs l
                             JOIN metadata_jobs j ON j.id=l.job_id AND j.user_id=l.user_id
                             LEFT JOIN datasets d ON d.id=j.dataset_id AND d.user_id=j.user_id
                             WHERE l.user_id=? AND j.batch_id=? AND l.id>?
                             ORDER BY l.id LIMIT ?''',
                           (user_id, batch_id, max(0, int(after_id)),
                            min(300, max(1, int(limit)))))
        return [dict(row) for row in rows]

    def _latest_pause_group(self, user_id: int) -> str | None:
        row = self.db.one('''SELECT cancel_group_id FROM metadata_jobs
                             WHERE user_id=? AND cancel_group_id IS NOT NULL
                               AND (status='paused' OR (status='running' AND stop_action='pause'))
                             ORDER BY id DESC LIMIT 1''', (user_id,))
        return row['cancel_group_id'] if row else None

    def _resumable_metadata_count(self, user_id: int) -> int:
        token = self._latest_pause_group(user_id)
        if not token:
            return 0
        row = self.db.one('''SELECT COUNT(*) AS n FROM metadata_jobs j
                             WHERE j.user_id=? AND j.cancel_group_id=?
                               AND (j.status='paused' OR (j.status='running' AND j.stop_action='pause'))
                               AND NOT EXISTS (
                                 SELECT 1 FROM metadata_jobs newer
                                 WHERE newer.user_id=j.user_id AND newer.dataset_id=j.dataset_id
                                   AND newer.id>j.id AND newer.status IN ('pending','running','done'))''',
                          (user_id, token))
        return row['n']

    def pause_metadata(self, user_id: int) -> dict:
        """Pause this user's batch without losing its original jobs or progress."""
        token = uuid.uuid4().hex
        with self.db.connect() as conn:
            counts = {row['status']: row['n'] for row in conn.execute(
                "SELECT status,COUNT(*) AS n FROM metadata_jobs WHERE user_id=? AND workflow_id IS NULL AND status IN ('pending','running') GROUP BY status",
                (user_id,))}
            conn.execute('UPDATE user_settings SET metadata_paused=1 WHERE user_id=?', (user_id,))
            conn.execute("""UPDATE metadata_jobs SET status='paused',cancel_requested=1,
                            stop_action='pause',cancel_group_id=?,
                            finished_at=CURRENT_TIMESTAMP,error=NULL
                            WHERE user_id=? AND workflow_id IS NULL AND status='pending'""", (token, user_id))
            conn.execute("""UPDATE metadata_jobs SET cancel_requested=1,stop_action='pause',cancel_group_id=?
                            WHERE user_id=? AND workflow_id IS NULL AND status='running'""", (token, user_id))
        return {'queued_paused': counts.get('pending', 0),
                'running_pause_requested': counts.get('running', 0)}

    def terminate_metadata(self, user_id: int) -> dict:
        """Permanently end queued/paused jobs; preserve results already committed."""
        with self.db.connect() as conn:
            batch_ids = [row['batch_id'] for row in conn.execute('''SELECT DISTINCT batch_id FROM metadata_jobs
                WHERE user_id=? AND workflow_id IS NULL AND batch_id IS NOT NULL AND status IN ('pending','paused','running')''',
                (user_id,))]
            counts = {row['status']: row['n'] for row in conn.execute(
                "SELECT status,COUNT(*) AS n FROM metadata_jobs WHERE user_id=? AND workflow_id IS NULL AND status IN ('pending','paused','running') GROUP BY status",
                (user_id,))}
            conn.execute('UPDATE user_settings SET metadata_paused=0 WHERE user_id=?', (user_id,))
            conn.execute("""UPDATE metadata_jobs SET status='terminated',cancel_requested=1,
                            stop_action='terminate',cancel_group_id=NULL,
                            finished_at=CURRENT_TIMESTAMP,error=NULL
                            WHERE user_id=? AND workflow_id IS NULL AND status IN ('pending','paused')""", (user_id,))
            conn.execute("""UPDATE metadata_jobs SET cancel_requested=1,stop_action='terminate',
                            cancel_group_id=NULL WHERE user_id=? AND workflow_id IS NULL AND status='running'""", (user_id,))
            for batch_id in batch_ids:
                conn.execute('''UPDATE metadata_batches SET remaining=(SELECT COUNT(*) FROM metadata_jobs
                    WHERE user_id=? AND batch_id=? AND status IN ('pending','running','paused'))
                    WHERE id=? AND user_id=?''', (user_id, batch_id, batch_id, user_id))
        for batch_id in batch_ids:
            self._record_metadata_report_if_complete(user_id, batch_id)
        return {'queued_terminated': counts.get('pending', 0) + counts.get('paused', 0),
                'running_stop_requested': counts.get('running', 0)}

    def cancel_metadata(self, user_id: int) -> dict:
        return self.terminate_metadata(user_id)

    def resume_metadata(self, user_id: int) -> int:
        """Resume only the latest stopped set, preserving its batch and completed jobs."""
        token = self._latest_pause_group(user_id)
        with self.db.connect() as conn:
            conn.execute('UPDATE user_settings SET metadata_paused=0 WHERE user_id=?', (user_id,))
            if not token:
                return 0
            rows = list(conn.execute('''SELECT j.id,j.status FROM metadata_jobs j
                          WHERE j.user_id=? AND j.cancel_group_id=?
                            AND (j.status='paused' OR (j.status='running' AND j.stop_action='pause'))
                            AND NOT EXISTS (
                              SELECT 1 FROM metadata_jobs newer
                              WHERE newer.user_id=j.user_id AND newer.dataset_id=j.dataset_id
                                AND newer.id>j.id AND newer.status IN ('pending','running','done'))''',
                                     (user_id, token)))
            for row in rows:
                if row['status'] == 'paused':
                    conn.execute("""UPDATE metadata_jobs SET status='pending',cancel_requested=0,
                                    stop_action=NULL,error=NULL,finished_at=NULL
                                    WHERE id=? AND user_id=? AND status='paused'""",
                                 (row['id'], user_id))
                else:
                    conn.execute("""UPDATE metadata_jobs SET cancel_requested=0,stop_action=NULL
                                    WHERE id=? AND user_id=? AND status='running'""",
                                 (row['id'], user_id))
        return len(rows)

    def _metadata_job_cancelled(self, job_id: int, user_id: int, retry_count: int) -> bool:
        row = self.db.one('SELECT cancel_requested,retry_count FROM metadata_jobs WHERE id=? AND user_id=?',
                          (job_id, user_id))
        return row is None or bool(row['cancel_requested']) or row['retry_count'] != retry_count

    def recover_interrupted_metadata_jobs(self) -> int:
        """Requeue work left running by a previous single-process service instance."""
        with self.db.connect() as conn:
            conn.execute("""UPDATE metadata_jobs SET status='paused',finished_at=CURRENT_TIMESTAMP
                            WHERE status='running' AND stop_action='pause'""")
            conn.execute("""UPDATE metadata_jobs SET status='terminated',finished_at=CURRENT_TIMESTAMP
                            WHERE status='running' AND stop_action='terminate'""")
            return conn.execute("""UPDATE metadata_jobs SET status='pending',error=NULL,started_at=NULL
                                   WHERE status='running'""").rowcount

    def _expire_metadata_jobs(self) -> set[tuple[int, int]]:
        """Retry one timed-out attempt, then fail; fence late results from old workers."""
        expired: set[tuple[int, int]] = set()
        completed_batches: set[tuple[int, int]] = set()
        with self.db.connect() as conn:
            rows = list(conn.execute("""SELECT id,user_id,dataset_id,batch_id,retry_count,stop_action
                FROM metadata_jobs WHERE status='running' AND started_at IS NOT NULL
                AND started_at<=datetime('now','-5 minutes')"""))
            for row in rows:
                action = row['stop_action']
                if action == 'pause':
                    status, error = 'paused', None
                elif action == 'terminate':
                    status, error = 'terminated', None
                elif row['retry_count'] == 0:
                    status, error = 'pending', None
                else:
                    status, error = 'failed', '元数据任务单次执行超过 5 分钟；自动重试后仍超时'
                updated = conn.execute('''UPDATE metadata_jobs SET status=?,error=?,
                    retry_count=retry_count+?,started_at=NULL,
                    cancel_requested=?,finished_at=CASE WHEN ?='pending' THEN NULL ELSE CURRENT_TIMESTAMP END
                    WHERE id=? AND status='running' AND retry_count=?
                    AND started_at<=datetime('now','-5 minutes')''',
                    (status, error, int(status == 'pending'), int(status != 'pending'),
                     status, row['id'], row['retry_count'])).rowcount
                if not updated:
                    continue
                expired.add((row['id'], row['retry_count']))
                message = ('执行超过 5 分钟，本次尝试超时；自动重试 1/1' if status == 'pending'
                           else error or f'执行超过 5 分钟；状态改为{status}')
                conn.execute('''INSERT INTO metadata_job_logs(user_id,job_id,level,message)
                    VALUES(?,?,?,?)''', (row['user_id'], row['id'], 'warning' if status == 'pending'
                                        else 'error', message))
                diagnostic_logger.warning('元数据任务超时 user=%s job=%s dataset=%s '
                                          'attempt=%s status=%s', row['user_id'], row['id'],
                                          row['dataset_id'], row['retry_count'] + 1, status)
                if status in {'failed', 'terminated'} and row['batch_id']:
                    conn.execute('''UPDATE metadata_batches SET remaining=MAX(0,remaining-1)
                        WHERE id=? AND user_id=?''', (row['batch_id'], row['user_id']))
                    completed_batches.add((row['user_id'], row['batch_id']))
        for user_id, batch_id in completed_batches:
            self._record_metadata_report_if_complete(user_id, batch_id)
        return expired

    def dispatch_metadata_jobs(self) -> int:
        """Start independent jobs up to each group's endpoint count and the global cap."""
        with self._job_lock:
            expired = self._expire_metadata_jobs()
            for future, key in self._metadata_active.items():
                if key[3:] in expired:
                    future.cancel()  # A running thread cannot be interrupted, but a queued one can.
            self._metadata_active = {future: key for future, key in self._metadata_active.items()
                                     if not future.done() and key[3:] not in expired}
            active_by_group = Counter(key[:2] for key in self._metadata_active.values())
            active_by_batch = Counter(key[:3] for key in self._metadata_active.values())
            remaining = self.config.max_llm_concurrency - len(self._metadata_active)
            if remaining <= 0:
                return 0
            with self.db.connect() as conn:
                pending = list(conn.execute('''SELECT j.*,COALESCE(j.llm_group_id,s.metadata_llm_group_id) AS effective_group_id,
                    g.endpoints_json FROM metadata_jobs j
                    JOIN user_settings s ON s.user_id=j.user_id
                    LEFT JOIN endpoint_groups g ON g.id=COALESCE(j.llm_group_id,s.metadata_llm_group_id)
                                               AND g.user_id=j.user_id
                    WHERE j.status='pending' AND (s.metadata_paused=0 OR j.workflow_id IS NOT NULL)
                    ORDER BY j.id'''))
                dispatched = 0
                for row in pending:
                    if remaining == 0:
                        break
                    job = dict(row)
                    group_key = (job['user_id'], job['effective_group_id'])
                    key = (*group_key, job['batch_id'])
                    endpoints = json.loads(job['endpoints_json']) if job['endpoints_json'] else []
                    group_limit = min(self.config.max_llm_concurrency, len(endpoints)) if endpoints else 1
                    requested = int(job['llm_concurrency'] or 0)
                    batch_limit = min(group_limit, requested) if requested > 0 else group_limit
                    if active_by_group[group_key] >= group_limit or active_by_batch[key] >= batch_limit:
                        continue
                    if conn.execute("""UPDATE metadata_jobs SET status='running',
                                    started_at=CURRENT_TIMESTAMP WHERE id=? AND status='pending'""",
                                    (job['id'],)).rowcount != 1:
                        continue
                    future = self._metadata_executor.submit(self._process_metadata_job, job)
                    self._metadata_active[future] = (*key, job['id'], job['retry_count'])
                    active_by_group[group_key] += 1
                    active_by_batch[key] += 1
                    remaining -= 1
                    dispatched += 1
            return dispatched

    def process_one_metadata_job(self):
        """Synchronous single-job entry point, also useful for diagnostics/tests."""
        if not self._job_lock.acquire(blocking=False):
            return
        try:
            with self.db.connect() as conn:
                job = conn.execute("""SELECT j.* FROM metadata_jobs j
                                JOIN user_settings s ON s.user_id=j.user_id
                                WHERE j.status='pending' AND s.metadata_paused=0
                                ORDER BY j.id LIMIT 1""").fetchone()
                if not job:
                    return
                job = dict(job)
                conn.execute("UPDATE metadata_jobs SET status='running',started_at=CURRENT_TIMESTAMP WHERE id=?",
                             (job['id'],))
        finally:
            self._job_lock.release()
        self._process_metadata_job(job)

    def _process_metadata_job(self, job: dict):
        from .metadata import MetadataCancelled, enrich_dataset
        pending_logs: list[tuple[int, int, str, str]] = []
        log_lock = threading.Lock()
        last_log_flush = 0.0

        def log_batch_progress(event: str, status: str = ''):
            if not job.get('batch_id'):
                return
            batch = self.db.one('SELECT total,remaining FROM metadata_batches WHERE id=? AND user_id=?',
                                (job['batch_id'], job['user_id']))
            if not batch:
                return
            completed = max(0, batch['total'] - batch['remaining'])
            diagnostic_logger.info(
                '元数据批次进度 user=%s batch=%s event=%s job=%s dataset=%s status=%s '
                'completed=%s total=%s remaining=%s batch_percent=%s current_stage=单数据集处理 '
                'remaining_stages=等待中的数据集→批次完成报告',
                job['user_id'], job['batch_id'], event, job['id'], job['dataset_id'],
                status or 'running', completed, batch['total'], batch['remaining'],
                _progress_percent(completed, batch['total']))

        def flush_logs(*, force: bool = False) -> None:
            nonlocal last_log_flush
            with log_lock:
                now = time.monotonic()
                if not pending_logs or (not force and len(pending_logs) < 8
                                        and now - last_log_flush < 2):
                    return
                rows = pending_logs[:]
                pending_logs.clear()
                last_log_flush = now
                try:
                    with self.db.connect() as conn:
                        conn.executemany('''INSERT INTO metadata_job_logs(user_id,job_id,level,message)
                                            VALUES(?,?,?,?)''', rows)
                except sqlite3.Error:
                    pass  # Diagnostics must never change the outcome of an LLM task.

        def trace(level: str, message: str):
            with log_lock:
                pending_logs.append((job['user_id'], job['id'], level, str(message)[:2000]))
            flush_logs(force=level == 'error')

        trace('info', '任务开始执行')
        log_batch_progress('任务开始')
        try:
            enrich_dataset(self.db, self.config, job['user_id'], job['dataset_id'],
                           force=bool(job['force']), keep_snapshot=bool(job['keep_snapshot']),
                           group_id_override=job['llm_group_id'],
                           job_id=job['id'], job_retry_count=job['retry_count'],
                           cancelled=lambda: self._metadata_job_cancelled(
                               job['id'], job['user_id'], job['retry_count']),
                           trace=trace)
            status, error = 'done', None
        except MetadataCancelled:
            action = self.db.one('SELECT stop_action FROM metadata_jobs WHERE id=?',
                                 (job['id'],))
            status, error = ('paused' if action and action['stop_action'] == 'pause'
                             else 'terminated'), None
        except Exception as exc:
            action = self.db.one('SELECT stop_action FROM metadata_jobs WHERE id=?',
                                 (job['id'],))
            if action and action['stop_action'] in {'pause', 'terminate'}:
                status, error = ('paused' if action['stop_action'] == 'pause' else 'terminated'), None
            else:
                status, error = 'failed', str(exc)[:1000]
                trace('error', f'任务异常：{type(exc).__name__}: {exc}\n'
                      f'{traceback.format_exc(limit=4)}')
        report_ready = False
        with self.db.connect() as conn:
            updated = conn.execute('''UPDATE metadata_jobs SET status=?,error=?,finished_at=CURRENT_TIMESTAMP
                                      WHERE id=? AND status='running' AND retry_count=? ''',
                                   (status, error, job['id'], job['retry_count'])).rowcount
            if updated and status in {'done', 'failed', 'terminated'} and job.get('batch_id'):
                conn.execute('''UPDATE metadata_batches SET remaining=MAX(0,remaining-1)
                                WHERE id=? AND user_id=?''', (job['batch_id'], job['user_id']))
                remaining = conn.execute('SELECT remaining FROM metadata_batches WHERE id=?',
                                         (job['batch_id'],)).fetchone()
                report_ready = bool(remaining and remaining['remaining'] == 0)
        if not updated:
            flush_logs(force=True)
            return  # The watchdog already retried or finalized this attempt.
        trace('info' if status == 'done' else 'warning' if status != 'failed' else 'error',
              {'done': '任务完成', 'failed': '任务失败', 'paused': '任务已暂停',
               'terminated': '任务已终止'}.get(status, f'任务状态：{status}'))
        flush_logs(force=True)
        log_batch_progress('任务结束', status)
        if report_ready:
            self._record_metadata_report_if_complete(job['user_id'], job.get('batch_id'))

    def raw_children(self, user_id: int, path: str, query: str = '', limit: int = 500,
                     offset: int = 0, allowed_paths: set[str] | None = None):
        directory = self.resolve_user_path(user_id, path)
        if not directory.is_dir():
            raise ValueError('目录不存在')
        blocked = [Path(row['path']) for row in self.rules(user_id) if row['kind'] == 'deny']
        children = []
        skipped = 0
        with os.scandir(directory) as entries:
            for entry in entries:
                target = Path(entry.path)
                if entry.name.startswith('.') or any(is_under(target, item) for item in blocked):
                    continue
                if allowed_paths is not None and str(target) not in allowed_paths:
                    continue
                try:
                    kind = 'directory' if entry.is_dir(follow_symlinks=False) else 'file' if entry.is_file(follow_symlinks=False) else None
                    if kind:
                        if query and query.lower() not in entry.name.lower():
                            continue
                        if skipped < offset:
                            skipped += 1
                            continue
                        children.append({'name': entry.name, 'path': str(target), 'kind': kind,
                                         'size': entry.stat(follow_symlinks=False).st_size if kind == 'file' else None})
                except OSError:
                    continue
                if len(children) >= limit:
                    break
        children.sort(key=lambda item: (item['kind'] != 'directory', item['name'].lower()))
        return children

    def search_raw_tree(self, user_id: int, root_path: str, query: str,
                        max_entries: int = 10000, max_seconds: float = 3.0) -> dict:
        root = self.resolve_user_path(user_id, root_path)
        query = query.strip().lower()
        blocked = [Path(row['path']) for row in self.rules(user_id) if row['kind'] == 'deny']
        deadline = time.monotonic() + max_seconds
        results: set[str] = set()
        if query:
            for row in self.db.all('''SELECT path FROM datasets WHERE user_id=? AND status='active'
                AND (name LIKE ? OR name_zh LIKE ?) ORDER BY path LIMIT ?''',
                (user_id, f'%{query}%', f'%{query}%', max_entries)):
                current = Path(row['path'])
                if not is_under(current, root):
                    continue
                while is_under(current, root):
                    results.add(str(current))
                    if current == root:
                        break
                    current = current.parent
        seen = 0
        stack = [root]
        while stack and seen < max_entries and time.monotonic() < deadline:
            directory = stack.pop()
            try:
                with os.scandir(directory) as entries:
                    for entry in entries:
                        seen += 1
                        if seen >= max_entries or time.monotonic() >= deadline:
                            break
                        path = Path(entry.path)
                        if entry.name.startswith('.') or entry.name in {'__pycache__', 'tmp', 'build'} or any(is_under(path, item) for item in blocked):
                            continue
                        try:
                            is_dir = entry.is_dir(follow_symlinks=False)
                            is_file = entry.is_file(follow_symlinks=False)
                        except OSError:
                            continue
                        if query in entry.name.lower():
                            current = path
                            while is_under(current, root):
                                results.add(str(current))
                                if current == root:
                                    break
                                current = current.parent
                        if is_dir:
                            stack.append(path)
            except (OSError, PermissionError):
                continue
        return {'paths': results, 'truncated': bool(stack) or seen >= max_entries}

    def create_group(self, user_id: int, name: str, parent_id: int | None = None):
        name = name.strip()
        if not 1 <= len(name) <= 80:
            raise ValueError('Group 名称长度应为 1–80 位')
        if parent_id and not self.db.one('SELECT id FROM groups WHERE id=? AND user_id=?', (parent_id, user_id)):
            raise ValueError('上级 Group 不存在')
        with self.db.connect() as conn:
            return conn.execute('INSERT INTO groups(user_id,parent_id,name) VALUES(?,?,?)', (user_id, parent_id, name)).lastrowid

    def add_group_item(self, user_id: int, group_id: int, path: str, item_kind: str):
        if item_kind not in {'directory', 'dataset'}:
            raise ValueError('Group 条目类型无效')
        if not self.db.one('SELECT id FROM groups WHERE id=? AND user_id=?', (group_id, user_id)):
            raise ValueError('Group 不存在')
        resolved = self.resolve_user_path(user_id, path)
        if not resolved.is_dir():
            raise ValueError('目录不存在')
        if item_kind == 'dataset' and not self.db.one("SELECT id FROM datasets WHERE user_id=? AND path=? AND status='active'", (user_id, str(resolved))):
            raise ValueError('目录尚未注册为数据集')
        with self.db.connect() as conn:
            conn.execute('INSERT OR IGNORE INTO group_items(user_id,group_id,path,item_kind) VALUES(?,?,?,?)',
                         (user_id, group_id, str(resolved), item_kind))

    def groups(self, user_id: int):
        groups = [dict(row) for row in self.db.all('SELECT * FROM groups WHERE user_id=? ORDER BY name', (user_id,))]
        permissions = [Path(path) for path in self.allowed_root_paths(user_id)]
        for group in groups:
            group['items'] = [dict(row) for row in self.db.all(
                'SELECT * FROM group_items WHERE user_id=? AND group_id=? ORDER BY path',
                (user_id, group['id']))
                if any(is_under(Path(row['path']), path) for path in permissions)]
        return groups

    def export_metadata(self, user_id: int) -> bytes:
        fields = ('path', 'description', 'tags_json', 'metadata_details_json',
                  'metadata_source', 'metadata_updated_at')
        payload = {'version': 1, 'datasets': [
            {field: item[field] for field in fields} for item in self.datasets(user_id)
        ]}
        return json.dumps(payload, ensure_ascii=False, indent=2).encode('utf-8')

    def import_metadata(self, user_id: int, raw: bytes, *,
                        management_access: bool = False) -> dict:
        self._require_catalog_write(management_access)
        if len(raw) > 50_000_000:
            raise ValueError('元数据导入文件不能超过 50 MB')
        payload = json.loads(raw)
        if not isinstance(payload, dict) or payload.get('version') != 1 or not isinstance(payload.get('datasets'), list):
            raise ValueError('元数据文件格式无效')
        by_path = {item['path']: item for item in self.datasets(user_id)}
        imported, skipped = 0, []
        with self.db.connect() as conn:
            for item in payload['datasets']:
                if not isinstance(item, dict) or not isinstance(item.get('path'), str):
                    continue
                path = str(Path(item['path']).expanduser().resolve())
                current = by_path.get(path)
                if not current or not Path(path).is_dir():
                    skipped.append(path)
                    continue
                try:
                    tags = json.loads(item.get('tags_json') or '{}')
                    details = json.loads(item.get('metadata_details_json') or '{}')
                except (TypeError, ValueError):
                    skipped.append(path)
                    continue
                if not isinstance(tags, dict) or not isinstance(details, dict):
                    skipped.append(path)
                    continue
                tags = {str(key)[:80]: [str(value)[:80] for value in values[:20]]
                        for key, values in tags.items() if isinstance(values, list)}
                details.pop('run_id', None)
                encoded_details = json.dumps(details, ensure_ascii=False)
                if len(encoded_details) > 100_000:
                    skipped.append(path)
                    continue
                if current['description'] or current['tags_json'] != '{}':
                    conn.execute('''INSERT INTO catalog_metadata_snapshots(user_id,dataset_id,description,tags_json,
                                    metadata_source,metadata_details_json) VALUES(?,?,?,?,?,?)''',
                                 (user_id, current['id'], current['description'], current['tags_json'],
                                  current['metadata_source'], current['metadata_details_json']))
                conn.execute('''UPDATE datasets SET description=?,tags_json=?,metadata_details_json=?,
                                metadata_source='import',metadata_updated_at=CURRENT_TIMESTAMP
                                WHERE id=? AND user_id=?''',
                             (str(item.get('description') or '')[:1000], json.dumps(tags, ensure_ascii=False),
                              encoded_details, current['id'], user_id))
                imported += 1
        return {'imported': imported, 'skipped': skipped}

    def export_registry(self, user_id: int) -> bytes:
        datasets = self.datasets(user_id)
        by_id = {item['id']: item for item in datasets}
        fields = ('path', 'name', 'name_zh', 'name_source', 'level', 'direct_bytes', 'total_bytes',
                  'file_count', 'direct_files', 'data_file_count', 'direct_data_files',
                  'formats', 'format_bytes_json', 'sample_paths', 'readme_path', 'description',
                  'tags_json', 'metadata_details_json',
                  'metadata_source', 'metadata_updated_at', 'discovery_source')
        payload = {'version': 2, 'roots': [row['path'] for row in self.roots(user_id)],
                   'allow': [row['path'] for row in self.rules(user_id) if row['kind'] == 'allow'],
                   'deny': [row['path'] for row in self.rules(user_id) if row['kind'] == 'deny'],
                   'datasets': [{**{field: item[field] for field in fields},
                                 'parent_path': by_id[item['parent_id']]['path'] if item['parent_id'] in by_id else None}
                                for item in datasets]}
        return json.dumps(payload, ensure_ascii=False, indent=2).encode('utf-8')

    def import_registry(self, user_id: int, raw: bytes, *,
                        management_access: bool = False) -> dict:
        self._require_catalog_write(management_access)
        if len(raw) > 50_000_000:
            raise ValueError('导入文件不能超过 50 MB')
        payload = json.loads(raw)
        if not isinstance(payload, dict) or payload.get('version') not in (1, 2):
            raise ValueError('注册表版本不受支持')
        added, missing = 0, []
        for raw_root in payload.get('roots', []):
            target = Path(raw_root).expanduser().resolve()
            if target.is_dir():
                try:
                    self.add_root(user_id, str(target))
                    added += 1
                except (PermissionError, ValueError):
                    missing.append(str(target))
            else:
                missing.append(str(target))
        for kind in ('allow', 'deny'):
            for raw_path in payload.get(kind, []):
                target = Path(raw_path).expanduser().resolve()
                if target.is_dir():
                    try:
                        self.add_rule(user_id, str(target), kind)
                        added += 1
                    except (PermissionError, ValueError):
                        missing.append(str(target))
                else:
                    missing.append(str(target))
        if payload['version'] == 2:
            return self._import_snapshot(user_id, payload, added, missing)
        for item in payload.get('datasets', []):
            path = str(Path(item['path']).expanduser().resolve())
            if not Path(path).is_dir():
                missing.append(path)
                continue
            try:
                self.add_rule(user_id, path, 'allow')
            except (PermissionError, ValueError):
                missing.append(path)
                continue
            added += 1
        # Materialize imported registrations before applying their saved metadata.
        self.scan(user_id)
        with self.db.connect() as conn:
            for item in payload.get('datasets', []):
                path = str(Path(item['path']).expanduser().resolve())
                if path in missing:
                    continue
                conn.execute('''UPDATE datasets SET description=?,tags_json=?,metadata_source='import'
                                WHERE user_id=? AND path=?''',
                             (str(item.get('description', ''))[:1000],
                              json.dumps(item.get('tags') or {}, ensure_ascii=False), user_id, path))
        return {'added': added, 'missing': sorted(set(missing))}

    def _import_snapshot(self, user_id: int, payload: dict, added: int, missing: list[str]) -> dict:
        roots = self.roots(user_id)
        imported_paths = set()
        for item in payload.get('datasets', []):
            if not isinstance(item, dict) or not isinstance(item.get('path'), str):
                continue
            path = Path(item['path']).expanduser().resolve()
            root = next((root for root in roots if is_under(path, Path(root['path']))), None)
            if not path.is_dir() or not root:
                missing.append(str(path))
                continue
            sample_paths = []
            try:
                raw_samples = json.loads(item.get('sample_paths') or '[]')
            except (TypeError, ValueError):
                raw_samples = []
            for raw_sample in raw_samples if isinstance(raw_samples, list) else []:
                if isinstance(raw_sample, str):
                    sample = Path(raw_sample).expanduser().resolve()
                    if is_under(sample, path) and sample.is_file():
                        sample_paths.append(str(sample))
            readme_path = item.get('readme_path')
            if isinstance(readme_path, str):
                readme = Path(readme_path).expanduser().resolve()
                readme_path = str(readme) if is_under(readme, path) and readme.is_file() else None
            else:
                readme_path = None
            try:
                formats = json.loads(item.get('formats') or '[]')
            except (TypeError, ValueError):
                formats = []
            formats = [str(value)[:40] for value in formats[:50]] if isinstance(formats, list) else []
            try:
                format_bytes = json.loads(item.get('format_bytes_json') or '{}')
            except (TypeError, ValueError):
                format_bytes = {}
            format_bytes = {str(key)[:40]: max(0, int(value))
                            for key, value in format_bytes.items()
                            if isinstance(key, str) and isinstance(value, (int, float))} \
                if isinstance(format_bytes, dict) else {}
            try:
                tags = json.loads(item.get('tags_json') or '{}')
            except (TypeError, ValueError):
                tags = {}
            tags = {str(key)[:80]: [str(value)[:80] for value in values[:12]]
                    for key, values in tags.items() if isinstance(values, list)} if isinstance(tags, dict) else {}
            try:
                metadata_details = json.loads(item.get('metadata_details_json') or '{}')
            except (TypeError, ValueError):
                metadata_details = {}
            if not isinstance(metadata_details, dict):
                metadata_details = {}
            metadata_details.pop('run_id', None)
            imported_paths.add(str(path))
            with self.db.connect() as conn:
                conn.execute('''INSERT INTO catalog_datasets(user_id,root_id,path,name,level,status)
                                VALUES(?,?,?,?,?,'active') ON CONFLICT(path) DO UPDATE SET
                                name=excluded.name,level=excluded.level,status='active' ''',
                             (user_id, root['id'], str(path), str(item.get('name') or path.name)[:160],
                              max(1, min(4, int(item.get('level') or 1)))))
                conn.execute('''UPDATE datasets SET name_zh=?,name_source=?,direct_bytes=?,total_bytes=?,file_count=?,
                                direct_files=?,data_file_count=?,direct_data_files=?,formats=?,format_bytes_json=?,sample_paths=?,
                                readme_path=?,description=?,tags_json=?,metadata_details_json=?,metadata_source=?,metadata_updated_at=?,
                                discovery_source=? WHERE user_id=? AND path=?''',
                             (str(item.get('name_zh') or '')[:80], item.get('name_source', 'path'),
                              int(item.get('direct_bytes') or 0),
                              int(item.get('total_bytes') or 0), int(item.get('file_count') or 0),
                              int(item.get('direct_files') or 0), int(item.get('data_file_count') or 0),
                              int(item.get('direct_data_files') or 0), json.dumps(formats),
                              json.dumps(format_bytes), json.dumps(sample_paths), readme_path,
                              str(item.get('description') or '')[:1000], json.dumps(tags, ensure_ascii=False),
                              json.dumps(metadata_details, ensure_ascii=False),
                              item.get('metadata_source') or 'import', item.get('metadata_updated_at'),
                              item.get('discovery_source') or 'import', user_id, str(path)))
            added += 1
        with self.db.connect() as conn:
            for item in payload.get('datasets', []):
                path = str(Path(item['path']).expanduser().resolve()) if isinstance(item, dict) and item.get('path') else ''
                parent_path = item.get('parent_path') if isinstance(item, dict) else None
                if path not in imported_paths:
                    continue
                parent_id = None
                if parent_path and is_under(Path(path), Path(parent_path).expanduser().resolve()) and path != str(Path(parent_path).expanduser().resolve()):
                    parent = conn.execute('SELECT id FROM datasets WHERE user_id=? AND path=?',
                                          (user_id, str(Path(parent_path).expanduser().resolve()))).fetchone()
                    parent_id = parent['id'] if parent else None
                conn.execute('UPDATE datasets SET parent_id=? WHERE user_id=? AND path=?',
                             (parent_id, user_id, path))
        return {'added': added, 'missing': sorted(set(missing))}
