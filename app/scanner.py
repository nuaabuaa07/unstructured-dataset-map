"""Metadata-only NFS discovery. File contents are never read during a scan."""

from __future__ import annotations

import json
import os
import random
import stat
import time
from dataclasses import dataclass, field
from itertools import chain
from pathlib import Path
from typing import Callable

from .database import Database


DATA_SUFFIXES = ('.json', '.jsonl', '.ndjson', '.parquet', '.txt', '.json.zst', '.jsonl.zst', '.ndjson.zst', '.txt.zst', '.json.zsd', '.jsonl.zsd', '.ndjson.zsd', '.txt.zsd', '.json.gz', '.jsonl.gz', '.ndjson.gz', '.txt.gz')
SKIP_NAMES = {'.git', '.cache', '__pycache__', 'tmp', 'temp', 'build'}
STRUCTURAL_NAMES = {'data', 'datasets', 'subsets', 'corpus', 'raw', 'cleaned', 'files', 'shards', 'splits'}
AUXILIARY_NAMES = {'meta', 'metadata', 'notes', 'scripts', 'config', 'configs', 'logs'}


def is_python_environment_path(path: Path) -> bool:
    """Never classify installed packages or virtualenv internals as datasets."""
    return any(name in {'site-packages', 'dist-packages', '.venv', 'venv', 'virtualenv'}
               or name.endswith(('_venv', '-venv', '.dist-info', '.egg-info'))
               for name in (part.lower() for part in path.parts))


class ScanCancelled(Exception):
    """The user requested a cooperative stop; leave the current root unchanged."""


def is_data_file(name: str) -> bool:
    lower = name.lower()
    return lower.endswith(DATA_SUFFIXES) and not lower.startswith('.') and lower not in {'dataset_info.json', 'dataset_infos.json', 'manifest.json', 'stats.json', 'statistics.json'}


def format_of(name: str) -> str:
    lower = name.lower()
    for suffix in ('.jsonl.zst', '.jsonl.zsd', '.json.zst', '.json.zsd', '.ndjson.zst', '.ndjson.zsd', '.txt.zst', '.txt.zsd', '.jsonl.gz', '.ndjson.gz', '.json.gz', '.txt.gz', '.parquet', '.jsonl', '.ndjson', '.json', '.txt'):
        if lower.endswith(suffix):
            return suffix.lstrip('.')
    return Path(name).suffix.lower().lstrip('.')


def is_under(path: Path, parent: Path) -> bool:
    return path == parent or parent in path.parents


@dataclass
class Node:
    path: Path
    depth: int
    children: list['Node'] = field(default_factory=list)
    direct_bytes: int = 0
    direct_files: int = 0
    direct_data_files: int = 0
    total_bytes: int = 0
    file_count: int = 0
    data_file_count: int = 0
    formats: set[str] = field(default_factory=set)
    format_bytes: dict[str, int] = field(default_factory=dict)
    sample_paths: list[str] = field(default_factory=list)
    readme_path: str | None = None
    sampled_file_count: int = 0
    physical_subdirs: int = 0
    physical_non_data_files: int = 0
    partial: bool = False

    def add_sample_path(self, path: str):
        # Reservoir sampling is O(1) per file and does not favor directory listing order.
        self.sampled_file_count += 1
        if len(self.sample_paths) < 24:
            self.sample_paths.append(path)
        else:
            selected = random.randrange(self.sampled_file_count)
            if selected < 24:
                self.sample_paths[selected] = path

    def finish(self):
        self.partial = self.partial or any(child.partial for child in self.children)
        self.total_bytes = self.direct_bytes + sum(child.total_bytes for child in self.children)
        self.file_count = self.direct_files + sum(child.file_count for child in self.children)
        self.data_file_count = self.direct_data_files + sum(child.data_file_count for child in self.children)
        direct_samples = list(self.sample_paths)
        for child in self.children:
            self.formats.update(child.formats)
            for file_format, size in child.format_bytes.items():
                self.format_bytes[file_format] = self.format_bytes.get(file_format, 0) + size
        # Reserve room for distinct child directories, then fill from all candidates.
        data_children = [child for child in self.children if child.sample_paths]
        selected_children = random.sample(data_children, min(12, len(data_children)))
        reserved = [random.choice(child.sample_paths) for child in selected_children]
        self.sample_paths = list(dict.fromkeys(reserved))[:24]
        pool_sample: list[str] = []
        seen = 0
        for sample in chain.from_iterable(chain([direct_samples],
                                              (child.sample_paths for child in self.children))):
            seen += 1
            if len(pool_sample) < 24:
                pool_sample.append(sample)
            else:
                position = random.randrange(seen)
                if position < 24:
                    pool_sample[position] = sample
        for sample in pool_sample:
            if sample not in self.sample_paths and len(self.sample_paths) < 24:
                self.sample_paths.append(sample)


def discover(root: Path, deny: list[Path], deadline: float,
             progress: Callable[[int, int], None] | None = None,
             cancelled: Callable[[], bool] | None = None,
             allow: list[Path] | None = None) -> tuple[Node, int]:
    visited = 0
    files_seen = 0
    last_report = time.monotonic()

    def walk(path: Path, depth: int) -> Node:
        nonlocal visited, files_seen, last_report
        if cancelled and cancelled():
            raise ScanCancelled('用户已终止路径扫描')
        if time.monotonic() > deadline:
            raise TimeoutError('扫描超过时间预算，已保留旧索引；请提高 scan.max_seconds 或减少扫描范围')
        visited += 1
        if progress and time.monotonic() - last_report >= 0.5:
            progress(visited, files_seen)
            last_report = time.monotonic()
        node = Node(path, depth)
        eligible_data_directory = path.name.lower() not in AUXILIARY_NAMES
        try:
            with os.scandir(path) as iterator:
                entries = iterator
                for entry in entries:
                    if cancelled and cancelled():
                        raise ScanCancelled('用户已终止路径扫描')
                    now = time.monotonic()
                    if now > deadline:
                        raise TimeoutError('扫描超过时间预算，已保留旧索引；请提高 scan.max_seconds 或减少扫描范围')
                    if progress and now - last_report >= 0.5:
                        progress(visited, files_seen)
                        last_report = now
                    entry_path = Path(entry.path)
                    try:
                        is_directory = entry.is_dir(follow_symlinks=False)
                        if is_directory:
                            node.physical_subdirs += 1
                        elif (not entry.is_file(follow_symlinks=False)
                              or entry.name.startswith('.') or entry.name in SKIP_NAMES
                              or not is_data_file(entry.name)):
                            node.physical_non_data_files += 1
                    except (OSError, PermissionError):
                        # An unreadable entry cannot establish that this is a leaf.
                        node.physical_subdirs += 1
                        continue
                    white_branch = any(is_under(path, entry_path) or is_under(entry_path, path)
                                       for path in (allow or []))
                    if is_directory and is_python_environment_path(entry_path):
                        continue
                    if (entry.name in SKIP_NAMES or entry.name.startswith('.')) and not white_branch:
                        continue
                    try:
                        if is_directory:
                            child_path = entry_path
                            blocked = any(is_under(child_path, rule) for rule in deny)
                            # A whitelist path takes precedence over a deny rule, but
                            # unrelated siblings below that rule stay excluded.
                            if not blocked or white_branch:
                                node.children.append(walk(child_path, depth + 1))
                        else:
                            info = entry.stat(follow_symlinks=False)
                            if not stat.S_ISREG(info.st_mode):
                                continue
                            files_seen += 1
                            size = info.st_size
                            node.direct_bytes += size
                            node.direct_files += 1
                            lower_name = entry.name.lower()
                            if lower_name == 'readme.md':
                                node.readme_path = entry.path
                            if eligible_data_directory and is_data_file(entry.name):
                                node.direct_data_files += 1
                                file_format = format_of(entry.name)
                                node.formats.add(file_format)
                                node.format_bytes[file_format] = node.format_bytes.get(file_format, 0) + size
                                node.add_sample_path(entry.path)
                    except TimeoutError:
                        raise
                    except (OSError, PermissionError):
                        continue
        except TimeoutError:
            raise
        except (OSError, PermissionError):
            node.physical_subdirs += 1  # The unread remainder may contain a directory.
            node.partial = True
            node.finish()
            return node
        node.finish()
        return node

    result = walk(root, 0)
    if progress:
        progress(visited, files_seen)
    return result, visited


def discover_whitelist(root: Path, allow: list[Path], deny: list[Path], deadline: float,
                       progress: Callable[[int, int], None] | None = None,
                       cancelled: Callable[[], bool] | None = None) -> tuple[Node, int]:
    """Scan only the minimal whitelisted subtrees; synthesize their ancestor chain."""
    scopes = [path for path in allow if not any(path != other and is_under(path, other)
                                                for other in allow)]
    if root in scopes:
        return discover(root, deny, deadline, progress, cancelled, allow)
    tree = Node(root, 0, partial=True, physical_subdirs=1)
    nodes = {root: tree}
    visited = 0
    files = 0
    for scope in sorted(scopes):
        if cancelled and cancelled():
            raise ScanCancelled('用户已终止路径扫描')
        if not scope.is_dir():
            raise FileNotFoundError(f'白名单目录不存在或不可访问：{scope}')
        parent = root
        for part in scope.relative_to(root).parts[:-1]:
            path = parent / part
            if path not in nodes:
                ancestor = Node(path, len(path.relative_to(root).parts),
                                partial=True, physical_subdirs=1)
                nodes[parent].children.append(ancestor)
                nodes[path] = ancestor
            parent = path

        def scoped_progress(done: int, found_files: int):
            if progress:
                progress(visited + done, files + found_files)

        subtree, count = discover(scope, deny, deadline, scoped_progress, cancelled, allow)
        def assign_depth(node: Node):
            node.depth = len(node.path.relative_to(root).parts)
            for child in node.children:
                assign_depth(child)
        assign_depth(subtree)
        nodes[parent].children.append(subtree)
        visited += count
        files += subtree.file_count
    for node in sorted(nodes.values(), key=lambda item: item.depth, reverse=True):
        node.finish()
    if progress:
        progress(visited + len(nodes), files)
    return tree, visited + len(nodes)


def candidates(tree: Node, allow: list[Path]) -> list[tuple[Node, str]]:
    found: list[tuple[Node, str]] = []

    def visit(node: Node):
        if node.depth == 0:
            for child in node.children:
                visit(child)
            return
        if is_python_environment_path(node.path):
            return
        forced = node.path in allow
        allow_ancestor = any(is_under(path, node.path) for path in allow)
        useful_children = sum(child.data_file_count > 0 for child in node.children)
        visible = node.path.name.lower() not in STRUCTURAL_NAMES | AUXILIARY_NAMES
        proposed = (node.depth == 1 and (node.data_file_count > 0 or node.readme_path)) or (
            visible and node.data_file_count > 0 and (node.direct_data_files > 0 or useful_children >= 2)
        )
        if forced or allow_ancestor or proposed:
            found.append((node, 'allow' if forced else 'allow_ancestor' if allow_ancestor else 'auto'))
        for child in node.children:
            visit(child)

    visit(tree)
    return found


def rooted_candidates(items: list[tuple[Node, str]]) -> list[tuple[Node, str]]:
    """Keep candidate trees whose top-level dataset is a direct child of the scan root."""
    accepted_paths: set[Path] = set()
    accepted: list[tuple[Node, str]] = []
    for node, source in items:
        has_dataset_ancestor = any(parent in accepted_paths for parent in node.path.parents)
        if node.depth != 1 and not has_dataset_ancestor:
            continue
        accepted_paths.add(node.path)
        accepted.append((node, source))
    return accepted


def plan_dataset_hierarchy(items: list[tuple[Node, str]]) -> list[tuple[Node, str]]:
    """Compress optional intermediate directories; L4 is always a physical data leaf."""
    roots = {node.path for node, _ in items if node.depth == 1}
    branches: dict[Path, list[tuple[Node, str]]] = {path: [] for path in roots}
    for item in items:
        node = item[0]
        root = node.path if node.depth == 1 else next(
            (parent for parent in node.path.parents if parent in roots), None)
        if root is not None:
            branches[root].append(item)

    selected: set[Path] = set()
    for branch in branches.values():
        by_path = {node.path: node for node, _ in branch}
        branch_roots = {node.path for node, _ in branch if node.depth == 1}
        chosen = branch_roots | {node.path for node, source in branch if source == 'allow'}

        def valid(paths: set[Path]) -> bool:
            for path in paths:
                node = by_path[path]
                level = 1
                parent = next((ancestor for ancestor in path.parents if ancestor in paths), None)
                while parent is not None:
                    level += 1
                    parent = next((ancestor for ancestor in parent.parents if ancestor in paths), None)
                if node.depth == 1 and level != 1:
                    return False
                if level > 4 or (level == 4 and not is_data_leaf(node)):
                    return False
            return True

        if not valid(chosen):
            forced = sorted(str(path) for path in chosen - branch_roots)
            raise ValueError(f'白名单数据集与 L1–L4 叶子约束冲突：{forced}；已保留旧索引')

        # Earlier optional containers take precedence, but may not consume a level
        # needed by an explicitly whitelisted descendant.
        for node, _ in branch:
            if node.path in chosen or is_data_leaf(node):
                continue
            proposed = chosen | {node.path}
            if valid(proposed):
                chosen = proposed
        for node, _ in branch:
            if node.path in chosen or not is_data_leaf(node):
                continue
            proposed = chosen | {node.path}
            if valid(proposed):
                chosen = proposed
        selected.update(chosen)
    return [item for item in items if item[0].path in selected]


def is_data_leaf(node: Node) -> bool:
    return (node.physical_subdirs == 0 and node.direct_data_files > 0
            and node.physical_non_data_files == 0)


def limit_l1_descendants(items: list[tuple[Node, str]],
                         score: Callable[[list[Node]], dict[str, float]],
                         maximum: int = 300) -> tuple[list[tuple[Node, str]], list[dict]]:
    """Keep top-scoring descendants per L1, including whitelist ancestry."""
    by_path = {node.path: (node, source) for node, source in items}
    selected: set[Path] = set()
    reports: list[dict] = []
    for l1, _ in (item for item in items if item[0].depth == 1):
        descendants = [(node, source) for node, source in items
                       if node.path != l1.path and is_under(node.path, l1.path)]
        selected.add(l1.path)
        if len(descendants) <= maximum:
            selected.update(node.path for node, _ in descendants)
            continue
        required = {node.path for node, source in descendants if source in {'allow', 'allow_ancestor'}}
        selected.update(required)
        optional = [node for node, source in descendants if source not in {'allow', 'allow_ancestor'}]
        selected_count = len(required)
        if selected_count < maximum:
            scores = score(optional)
            expected = {str(node.path) for node in optional}
            if set(scores) != expected or any(not 0 <= value <= 1 for value in scores.values()):
                raise ValueError(f'LLM 目录评分不完整或无效：{l1.path}；已保留旧索引')
            for node in sorted(optional, key=lambda item: (-scores[str(item.path)], str(item.path))):
                ancestry = {parent for parent in node.path.parents if parent in by_path and parent != l1.path}
                needed = (ancestry | {node.path}) - selected
                if selected_count + len(needed) <= maximum:
                    selected.update(needed)
                    selected_count += len(needed)
        kept = sum(node.path in selected for node, _ in descendants)
        reports.append({'l1': str(l1.path), 'candidates': len(descendants),
                        'selected': kept, 'whitelist_required': len(required),
                        'whitelist_over_limit': len(required) > maximum})
    return [item for item in items if item[0].path in selected], reports


def validate_leaf_dataset_directory(path: str | Path) -> Path:
    """Reject nested directories before a one-click dataset workflow is submitted."""
    directory = Path(path).expanduser().resolve(strict=True)
    if not directory.is_dir():
        raise ValueError(f'数据集路径不是目录：{directory}')
    with os.scandir(directory) as entries:
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=True):
                    raise ValueError(f'只允许叶子目录；发现子目录：{entry.path}')
            except OSError as exc:
                raise ValueError(f'无法检查目录项：{entry.path}: {exc}') from exc
    return directory


def scan_root(db: Database, user_id: int, root_id: int, root_path: str, max_seconds: int,
              skip_existing: bool = True,
              progress: Callable[[int, int], None] | None = None,
              candidate_filter: Callable[[list[tuple[Node, str]]], set[str]] | None = None,
              cancelled: Callable[[], bool] | None = None,
              candidate_scorer: Callable[[list[Node]], dict[str, float]] | None = None,
              registration_progress: Callable[[int, int], None] | None = None,
              whitelist_only: bool = False,
              whitelist_paths: list[str] | None = None) -> dict:
    root = Path(root_path).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f'数据根目录不存在: {root}')
    rules = db.all('SELECT path,kind FROM path_rules WHERE user_id=?', (user_id,))
    configured_allow = [Path(row['path']) for row in rules
                        if row['kind'] == 'allow' and is_under(Path(row['path']), root)
                        and not is_python_environment_path(Path(row['path']))]
    allow = ([Path(path) for path in whitelist_paths if Path(path) in configured_allow]
             if whitelist_only and whitelist_paths is not None else configured_allow)
    if whitelist_only and not allow:
        raise ValueError(f'根目录下没有可扫描的白名单路径：{root}')
    registered_rows = ([dict(row) for row in db.all(
        "SELECT id,path,parent_id,level,status FROM datasets WHERE user_id=? AND root_id=?",
        (user_id, root_id))] if whitelist_only else [])
    if whitelist_only:
        for row in registered_rows:
            path = Path(row['path'])
            if (row['status'] == 'active' and row['level'] == 4
                    and any(scope != path and is_under(scope, path) for scope in allow)):
                raise ValueError(f'白名单路径位于现有 L4 数据集下，无法在定向扫描中保持叶子约束：'
                                 f'{path}；请启用根目录执行完整扫描')
    deny = [Path(row['path']) for row in rules if row['kind'] == 'deny'
            and (is_under(Path(row['path']), root) or is_under(root, Path(row['path'])))]
    if any(is_under(root, blocked) for blocked in deny) and not allow:
        return {'datasets': 0, 'directories': 0, 'root': str(root), 'skipped': True}
    started = time.monotonic()
    if whitelist_only:
        tree, directory_count = discover_whitelist(root, allow, deny, started + max_seconds,
                                                    progress, cancelled)
    else:
        tree, directory_count = discover(root, deny, started + max_seconds,
                                         progress, cancelled, allow)
    if cancelled and cancelled():
        raise ScanCancelled('用户已终止路径扫描')
    items = candidates(tree, allow)
    if whitelist_only:
        registered = {Path(row['path']) for row in registered_rows
                      if row['status'] == 'active'}
        anchored_l1 = {root / scope.relative_to(root).parts[0]
                       for scope in allow if scope != root}
        filtered = []
        for node, source in items:
            is_registered_ancestor = (node.path in registered and
                                      any(is_under(scope, node.path) for scope in allow))
            in_scope = any(is_under(node.path, scope) for scope in allow)
            if node.path in anchored_l1 or is_registered_ancestor or in_scope:
                filtered.append((node, 'allow' if is_registered_ancestor else source))
        items = filtered
    excluded = candidate_filter(items) if candidate_filter else set()
    if cancelled and cancelled():
        raise ScanCancelled('用户已终止路径扫描')
    items = [(node, source) for node, source in items if str(node.path) not in excluded]
    # A dataset hierarchy must be anchored at a direct child of the configured root.
    # If screening removes that anchor, do not promote a descendant to an orphan L1.
    # Whitelisted descendants already have explicit ancestor candidates above.
    items = rooted_candidates(items)
    if candidate_scorer is None:
        def missing_scorer(_nodes: list[Node]) -> dict[str, float]:
            raise ValueError('L1 子集候选超过 300 个；请在路径扫描中选择可用的 Endpoint Group 以进行 LLM 评分')
        candidate_scorer = missing_scorer
    items, limit_reports = limit_l1_descendants(items, candidate_scorer)
    for report in limit_reports:
        if report['selected'] > 300:
            raise ValueError(f"L1 子集超过 300 个且白名单不能被裁剪：{report['l1']}；已保留旧索引")
    items = plan_dataset_hierarchy(items)
    selected_paths = {node.path for node, _ in items}
    levels: dict[Path, int] = {}
    for node, _ in items:
        parent = next((path for path in node.path.parents if path in selected_paths), None)
        levels[node.path] = levels[parent] + 1 if parent else 1
        if ((levels[node.path] == 1 and node.depth != 1) or levels[node.path] > 4
                or (levels[node.path] == 4 and not is_data_leaf(node))):
            raise ValueError(f'数据集层级规划无效：{node.path}；已保留旧索引')
    if whitelist_only:
        existing_rows = registered_rows
        by_path = {Path(row['path']): row for row in existing_rows}
        for node, _ in items:
            old = by_path.get(node.path)
            if old and old['status'] == 'active' and old['level'] != levels[node.path]:
                outside = [row['path'] for row in existing_rows
                           if row['status'] == 'active' and Path(row['path']) not in selected_paths
                           and is_under(Path(row['path']), node.path)
                           and not any(is_under(Path(row['path']), scope) for scope in allow)]
                if outside:
                    raise ValueError(f'白名单扫描需调整 {node.path} 的层级，但仍有未扫描的子数据集；'
                                     '请改用完整根目录扫描')
        for l1 in (node for node, _ in items if node.depth == 1):
            untouched = {row['path'] for row in existing_rows
                         if row['status'] == 'active' and is_under(Path(row['path']), l1.path)
                         and Path(row['path']) != l1.path
                         and not any(is_under(Path(row['path']), scope) for scope in allow)}
            planned = {str(path) for path in selected_paths
                       if path != l1.path and is_under(path, l1.path)}
            if len(untouched | planned) > 300:
                raise ValueError(f'白名单扫描后 L1 子集将超过 300 个：{l1.path}；已保留旧索引')
    path_to_id: dict[Path, int] = {}
    visible: set[str] = set()
    new_dataset_ids: list[int] = []
    scanned_dataset_ids: list[int] = []
    if registration_progress:
        registration_progress(0, len(items))
    with db.connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        existing_by_path = {row['path']: row for row in conn.execute(
            'SELECT id,path,status,discovery_source FROM datasets WHERE user_id=?',
            (user_id,))}
        for position, (node, discovery) in enumerate(items, 1):
            if cancelled and cancelled():
                raise ScanCancelled('用户已终止路径扫描')
            path = str(node.path)
            visible.add(path)
            ancestor = next((parent for parent in node.path.parents if parent in path_to_id), None)
            parent_id = path_to_id[ancestor] if ancestor else None
            level = levels[node.path]
            existing = existing_by_path.get(path)
            if existing and (skip_existing or existing['discovery_source'] == 'manual'):
                path_to_id[node.path] = existing['id']
                scanned_dataset_ids.append(existing['id'])
                if existing['discovery_source'] == 'manual':
                    # Scan-derived facts may refresh, while user-owned name/tags/description stay intact.
                    if whitelist_only and node.partial:
                        conn.execute('''UPDATE datasets SET parent_id=?,level=?,status='active'
                                        WHERE id=?''', (parent_id, level, existing['id']))
                    else:
                        conn.execute('''UPDATE datasets SET direct_bytes=?,total_bytes=?,file_count=?,
                        direct_files=?,data_file_count=?,direct_data_files=?,formats=?,sample_paths=?,
                        readme_path=?,format_bytes_json=?,parent_id=?,level=?,status='active' WHERE id=?''',
                        (node.direct_bytes, node.total_bytes, node.file_count, node.direct_files,
                         node.data_file_count, node.direct_data_files, json.dumps(sorted(node.formats)),
                         json.dumps(node.sample_paths), node.readme_path, json.dumps(node.format_bytes),
                         parent_id, level, existing['id']))
                else:
                    # This newly introduced scan fact is safe to backfill even when the user
                    # asks to preserve the rest of an existing registration.
                    if whitelist_only and node.partial:
                        conn.execute('UPDATE datasets SET parent_id=?,level=? WHERE id=?',
                                     (parent_id, level, existing['id']))
                    else:
                        conn.execute('UPDATE datasets SET format_bytes_json=?,parent_id=?,level=? WHERE id=?',
                                     (json.dumps(node.format_bytes), parent_id, level, existing['id']))
                if existing['status'] != 'active':
                    conn.execute('''UPDATE datasets SET status='active',directory_created_at=NULL,
                                    directory_creation_checked_at=NULL WHERE id=?''', (existing['id'],))
                if registration_progress and position % 100 == 0:
                    registration_progress(position, len(items))
                continue
            if whitelist_only and node.partial and existing:
                conn.execute('''UPDATE datasets SET parent_id=?,level=?,status='active' WHERE id=?''',
                             (parent_id, level, existing['id']))
                path_to_id[node.path] = existing['id']
                scanned_dataset_ids.append(existing['id'])
                continue
            cursor = conn.execute('''
              INSERT INTO catalog_datasets (user_id,root_id,path,name,parent_id,level,direct_bytes,total_bytes,
                file_count,direct_files,data_file_count,direct_data_files,formats,format_bytes_json,
                sample_paths,readme_path,discovery_source,status)
              VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'active')
              ON CONFLICT(path) DO UPDATE SET
                name=CASE WHEN catalog_datasets.name_source='manual' THEN catalog_datasets.name ELSE excluded.name END,
                name_zh=CASE WHEN catalog_datasets.name_source='manual' THEN catalog_datasets.name_zh ELSE '' END,
                name_source=CASE WHEN catalog_datasets.name_source='manual' THEN 'manual' ELSE 'path' END,
                parent_id=excluded.parent_id,level=excluded.level,direct_bytes=excluded.direct_bytes,
                total_bytes=excluded.total_bytes,file_count=excluded.file_count,direct_files=excluded.direct_files,
                data_file_count=excluded.data_file_count,direct_data_files=excluded.direct_data_files,
                formats=excluded.formats,format_bytes_json=excluded.format_bytes_json,
                sample_paths=excluded.sample_paths,readme_path=excluded.readme_path,discovery_source=excluded.discovery_source,
                status='active',updated_at=CASE WHEN catalog_datasets.total_bytes!=excluded.total_bytes
                  OR catalog_datasets.file_count!=excluded.file_count OR catalog_datasets.formats!=excluded.formats
                  OR catalog_datasets.format_bytes_json!=excluded.format_bytes_json
                  OR catalog_datasets.readme_path IS NOT excluded.readme_path OR catalog_datasets.status!='active'
                  THEN CURRENT_TIMESTAMP ELSE catalog_datasets.updated_at END
            ''', (user_id, root_id, path, ' / '.join(node.path.relative_to(root).parts), parent_id, level, node.direct_bytes,
                  node.total_bytes, node.file_count, node.direct_files, node.data_file_count,
                  node.direct_data_files, json.dumps(sorted(node.formats)), json.dumps(node.format_bytes),
                  json.dumps(node.sample_paths), node.readme_path, discovery))
            path_to_id[node.path] = existing['id'] if existing else cursor.lastrowid
            scanned_dataset_ids.append(path_to_id[node.path])
            if not existing:
                new_dataset_ids.append(path_to_id[node.path])
            if registration_progress and position % 100 == 0:
                registration_progress(position, len(items))
        if cancelled and cancelled():
            raise ScanCancelled('用户已终止路径扫描')
        scoped_rows = conn.execute('''SELECT id,path FROM datasets WHERE user_id=? AND root_id=?
                                      AND discovery_source!='manual' AND status='active' ''',
                                   (user_id, root_id)).fetchall()
        for row in scoped_rows:
            path = Path(row['path'])
            if str(path) in visible:
                continue
            if whitelist_only and not any(is_under(path, scope) for scope in allow):
                continue
            # A personal blacklist or LLM rejection must not hide an existing
            # shared registration from other authorized accounts.
            if is_python_environment_path(path) or not path.is_dir():
                conn.execute("UPDATE catalog_datasets SET status='missing' WHERE id=?", (row['id'],))
        conn.execute('UPDATE roots SET last_scan_at=CURRENT_TIMESTAMP,last_scan_error=NULL WHERE id=? AND user_id=?', (root_id, user_id))
    if registration_progress:
        registration_progress(len(items), len(items))
    return {'datasets': len(items), 'directories': directory_count,
            'llm_rejected': len(excluded),
            'l1_limits': limit_reports,
            'new_dataset_ids': new_dataset_ids, 'scanned_dataset_ids': scanned_dataset_ids,
            'seconds': round(time.monotonic() - started, 2), 'root': str(root)}
