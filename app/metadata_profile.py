"""Bounded, evidence-bearing input pack for NFS dataset classification."""

from __future__ import annotations

import json
import math
import os
import random
import time
from collections import deque
from collections import Counter
from pathlib import Path
from typing import Any

from .config import Config
from .database import Database
from .readers import bounded_sample_structure, sample_file
from .scanner import format_of, is_data_file, is_under


def summarize(value: Any, depth: int = 0, text_budget: int = 1600) -> Any:
    """Never send whole giant fields or binary blobs to an LLM."""
    if depth >= 4:
        return {'type': type(value).__name__, 'truncated': True}
    if isinstance(value, str):
        if len(value) <= text_budget:
            return value
        side = min(max(1, math.ceil(len(value) * 0.1)), max(1, text_budget // 2))
        return {'head': value[:side], 'tail': value[-side:], 'length': len(value), 'truncated': True}
    if isinstance(value, bytes):
        return {'type': 'bytes', 'length': len(value)}
    if isinstance(value, list):
        return {'items': [summarize(item, depth + 1, text_budget) for item in value[:6]], 'length': len(value)}
    if isinstance(value, dict):
        if (value.get('type') == 'str' and value.get('truncated') is True
                and isinstance(value.get('head'), str) and isinstance(value.get('tail'), str)):
            side = max(1, text_budget // 2)
            return {**value, 'head': value['head'][:side], 'tail': value['tail'][-side:]}
        return {str(key)[:80]: summarize(item, depth + 1, text_budget)
                for key, item in list(value.items())[:30]}
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(value)[:160]


def _bounded_record(value: Any) -> Any:
    # First keep 10% from both ends of large fields, then progressively tighten.
    for text_budget in (1600, 400, 120):
        summary = summarize(value, text_budget=text_budget)
        serialized = json.dumps(summary, ensure_ascii=False, default=str)
        if len(serialized) <= 650:
            return summary
    return bounded_sample_structure(summary, 650)


def _readme_context(db: Database, config: Config, dataset: dict) -> list[dict]:
    parts = []
    current = dataset
    seen = set()
    remaining = config.max_readme_bytes
    while current and remaining > 0:
        source = current.get('readme_path')
        if source and source not in seen:
            seen.add(source)
            path = Path(source)
            if is_under(path.resolve(), Path(current['path']).resolve()) and path.is_file():
                with path.open('rb') as stream:
                    # Large README files are summarized in bounded LLM chunks later.
                    raw = stream.read(min(remaining, 128 * 1024))
                parts.append({'path': source, 'dataset_path': current['path'],
                              'text': raw.decode('utf-8', errors='replace')})
                remaining -= len(raw)
        parent_id = current.get('parent_id')
        current = dict(row) if parent_id and (row := db.one(
            'SELECT * FROM datasets WHERE id=? AND user_id=?', (parent_id, dataset['user_id']))) else None
    return parts


def _parent_context(db: Database, dataset: dict) -> list[dict]:
    parents = []
    parent_id = dataset.get('parent_id')
    while parent_id and len(parents) < 4:
        row = db.one('SELECT id,path,name,parent_id,description,tags_json FROM datasets WHERE id=? AND user_id=?',
                     (parent_id, dataset['user_id']))
        if not row:
            break
        parent = dict(row)
        try:
            tags = json.loads(parent['tags_json'] or '{}')
        except ValueError:
            tags = {}
        parents.append({'path': parent['path'], 'name': parent['name'],
                        'description': parent['description'][:500], 'tags': tags})
        parent_id = parent['parent_id']
    return parents


def _sample_paths(dataset: dict, max_files: int = 12, seed: int | None = None) -> list[Path]:
    try:
        candidates = [Path(path) for path in json.loads(dataset['sample_paths'] or '[]')]
    except (ValueError, TypeError):
        candidates = []
    root = Path(dataset['path']).resolve()
    by_directory: dict[str, list[Path]] = {}
    for candidate in candidates:
        # The scanner controls this list, but imported registries may contain arbitrary paths.
        if is_under(candidate.resolve(), root) and candidate.is_file():
            by_directory.setdefault(str(candidate.parent), []).append(candidate)
    rng = random.Random(seed)
    for files in by_directory.values():
        rng.shuffle(files)
    selected = []
    buckets = list(by_directory.values())
    while buckets and len(selected) < max_files:
        next_buckets = []
        for files in buckets:
            selected.append(files.pop())
            if files:
                next_buckets.append(files)
            if len(selected) >= max_files:
                break
        buckets = next_buckets
    return selected


def _inspect_directory(path: Path, *, max_entries: int = 1200,
                       max_depth: int = 5, max_seconds: float = 5.0) -> tuple[list[Path], dict]:
    """Bounded metadata-only fallback when the scan-time sample index is stale."""
    found: list[Path] = []
    summary: dict = {'directories': [], 'data_files': [], 'data_files_observed': 0,
                     'files_observed': 0, 'entries_examined': 0, 'truncated': False, 'errors': []}
    if not path.is_dir():
        return found, summary
    queue = deque([(path, 0)])
    deadline = time.monotonic() + max_seconds
    while queue and summary['entries_examined'] < max_entries and time.monotonic() < deadline:
        directory, depth = queue.popleft()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if summary['entries_examined'] >= max_entries or time.monotonic() >= deadline:
                        summary['truncated'] = True
                        break
                    summary['entries_examined'] += 1
                    if entry.name.startswith('.') or entry.is_symlink():
                        continue
                    candidate = Path(entry.path)
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if len(summary['directories']) < 20:
                                summary['directories'].append(str(candidate.relative_to(path))[:120])
                            if depth < max_depth:
                                queue.append((candidate, depth + 1))
                        elif entry.is_file(follow_symlinks=False):
                            summary['files_observed'] += 1
                            if is_data_file(entry.name):
                                summary['data_files_observed'] += 1
                                if len(summary['data_files']) < 12:
                                    summary['data_files'].append({
                                        'path': str(candidate.relative_to(path))[:120],
                                        'format': format_of(entry.name)})
                                if len(found) < 24:
                                    found.append(candidate)
                    except OSError as exc:
                        if len(summary['errors']) < 3:
                            summary['errors'].append(f'{candidate.name}: {exc}'[:180])
        except OSError as exc:
            if len(summary['errors']) < 3:
                summary['errors'].append(f'{directory.name}: {exc}'[:180])
    if queue or summary['entries_examined'] >= max_entries or time.monotonic() >= deadline:
        summary['truncated'] = True
    return found, summary


def _signals(fields: Counter, paths: list[Path]) -> dict:
    names = set(fields)
    structure = []
    for required, label in (({'text'}, '连续文本'), ({'prompt', 'response'}, '指令对'),
                            ({'messages'}, '消息列表'), ({'question', 'answer'}, '问答对'),
                            ({'chosen', 'rejected'}, '偏好对')):
        if required <= names:
            structure.append(label)
    splits = sorted({part.lower() for path in paths for part in path.parts
                     if part.lower() in {'train', 'test', 'validation', 'dev', 'eval'}})
    return {'data_structure_candidates': structure, 'splits': splits}


def build_input_pack(db: Database, config: Config, dataset: dict,
                     seed: int | None = None) -> dict:
    paths = _sample_paths(dataset, seed=seed)
    directory_evidence: dict = {}
    discovered_candidates: list[Path] = []
    if not paths:
        discovered_candidates, directory_evidence = _inspect_directory(Path(dataset['path']))
        paths = discovered_candidates[:12]
    rng = random.Random(seed)
    records = []
    field_counts: Counter = Counter()
    field_types: dict[str, Counter] = {}
    sampled_formats: Counter = Counter()
    sample_scopes = []
    tried: set[Path] = set()

    def collect(candidate_paths: list[Path]) -> None:
        for index, path in enumerate(candidate_paths):
            if len(records) >= 3:
                break
            tried.add(path)
            remaining_files = len(candidate_paths) - index
            per_file_limit = max(1, math.ceil((3 - len(records)) / remaining_files))
            try:
                rows, scope = sample_file(path, limit=per_file_limit, seed=rng.randrange(2**31),
                                          max_bytes=2 * 1024 * 1024, compact_chars=560)
            except (OSError, ValueError, RuntimeError, ImportError) as exc:
                sample_scopes.append({'file': str(path), 'error': str(exc)[:200]})
                continue
            sampled_formats[format_of(path.name)] += 1
            sample_scopes.append({'file': str(path), 'scope': scope})
            for row in rows[:3 - len(records)]:
                if isinstance(row, dict):
                    for name, value in row.items():
                        field = str(name)[:80]
                        if field == '__truncated_fields__':
                            continue
                        field_counts[field] += 1
                        value_type = value.get('type') if isinstance(value, dict) and value.get('truncated') else type(value).__name__
                        field_types.setdefault(field, Counter())[value_type] += 1
                records.append({'file': str(path), 'record': _bounded_record(row)})

    collect(paths)
    if not records:
        if not directory_evidence:
            discovered_candidates, directory_evidence = _inspect_directory(Path(dataset['path']))
        alternatives = [path for path in discovered_candidates if path not in tried][:12]
        collect(alternatives)
        paths = list(dict.fromkeys([*paths, *alternatives]))
    parent_context = _parent_context(db, dataset)
    root = db.one('SELECT path FROM roots WHERE id=? AND user_id=?',
                  (dataset['root_id'], dataset['user_id']))
    root_path = Path(root['path']) if root else Path(dataset['path'])
    try:
        relative_path = str(Path(dataset['path']).relative_to(root_path))
    except ValueError:
        relative_path = Path(dataset['path']).name
    try:
        formats = json.loads(dataset['formats'] or '[]')
    except ValueError:
        formats = []
    format_tags = []
    for fmt in formats:
        for part in str(fmt).upper().split('.'):
            if part not in format_tags:
                format_tags.append(part)
    dataset_path = Path(dataset['path'])
    child_names = sorted({path.relative_to(dataset_path).parts[0] for path in paths
                          if len(path.relative_to(dataset_path).parts) > 1})[:30]
    structure_profile = {'fields': [{'name': name, 'count': count,
                                     'types': dict(field_types.get(name, {}))}
                                    for name, count in field_counts.most_common(60)],
                         'sampled_formats': dict(sampled_formats),
                         'sample_scopes': sample_scopes,
                         'sampled_record_count': len(records)}
    if directory_evidence:
        structure_profile['directory_evidence'] = directory_evidence
    return {
        'dataset_context': {'path': dataset['path'], 'relative_path': relative_path,
                            'name': dataset['name'], 'level': dataset['level'],
                            'total_bytes': dataset['total_bytes'], 'file_count': dataset['file_count'],
                            'formats': formats, 'sampled_subdirectories': child_names},
        'parent_context': parent_context,
        'readme_context': _readme_context(db, config, dataset),
        'structure_profile': structure_profile,
        'sample_context': records,
        'rule_signals': _signals(field_counts, paths),
        'deterministic_formats': format_tags,
    }
