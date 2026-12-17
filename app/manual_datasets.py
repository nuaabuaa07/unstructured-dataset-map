"""User-owned manual dataset registration and optional AI draft generation."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from .llm_groups import group_completion
from .metadata import _messages, _parse_response, _validated_details, metadata_input_token_budget
from .metadata_profile import build_input_pack
from .metadata_schema import load_metadata_spec, normalize_tags
from .scanner import (discover, format_of, is_data_file, is_python_environment_path,
                      is_under, validate_leaf_dataset_directory)


def manual_datasets(service, user_id: int) -> list[dict]:
    return [dict(row) for row in service.db.all(
        "SELECT * FROM datasets WHERE user_id=? AND discovery_source='manual' ORDER BY path", (user_id,))]


def search_registered_datasets(service, user_id: int, query: str = '', limit: int = 100) -> list[dict]:
    """Search this user's registrations, including missing paths that may need correction."""
    needle = query.strip()
    pattern = f'%{needle}%'
    rows = service.db.all('''SELECT id,name,name_zh,path,description,level,status,discovery_source
        FROM datasets WHERE user_id=?
          AND (?='' OR name LIKE ? OR name_zh LIKE ? OR path LIKE ?)
        ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END,name,path LIMIT ?''',
        (user_id, needle, pattern, pattern, pattern, max(1, min(int(limit), 100))))
    return [dict(row) for row in rows]


def _profile(path: Path) -> dict:
    """A bounded NFS probe; this is deliberately not a full size/count scan."""
    pending = [path]
    samples: list[str] = []
    formats: set[str] = set()
    visited = 0
    deadline = time.monotonic() + 3
    while pending and visited < 300 and time.monotonic() < deadline:
        folder = pending.pop(0)
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    visited += 1
                    if visited > 300 or time.monotonic() >= deadline:
                        break
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False) and len(pending) < 40:
                        pending.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False) and is_data_file(entry.name):
                        formats.add(format_of(entry.name))
                        if len(samples) < 24:
                            samples.append(entry.path)
        except (OSError, PermissionError):
            continue
    readme = next((str(path / name) for name in ('README.md', 'readme.md', 'Readme.md')
                   if (path / name).is_file()), None)
    return {'formats': sorted(formats), 'sample_paths': samples, 'readme_path': readme}


def _context(service, user_id: int, raw_path: str, dataset_id: int | None = None,
             root_path: str | None = None) -> dict:
    if not raw_path or not Path(raw_path).is_absolute():
        raise ValueError('请输入数据集文件夹的绝对路径')
    path = service.resolve_user_path(user_id, raw_path)
    if is_python_environment_path(path):
        raise ValueError('Python 虚拟环境或已安装包目录不能注册为数据集')
    if not path.is_dir():
        raise ValueError('数据集目录不存在或不可访问')
    existing = service.db.one('SELECT id,discovery_source FROM datasets WHERE user_id=? AND path=?',
                              (user_id, str(path)))
    if existing and existing['id'] != dataset_id:
        raise ValueError('该路径已经注册为数据集，请在现有数据集上操作')
    roots = [root for root in service.roots(user_id) if is_under(path, Path(root['path']))]
    root = (next((item for item in roots if item['path'] == root_path), None)
            if root_path else max(roots, key=lambda item: len(item['path'])))
    if root is None:
        raise ValueError('所选数据根目录不存在或不包含该数据集')
    ancestors = [dict(row) for row in service.db.all(
        "SELECT id,path,level FROM datasets WHERE user_id=? AND root_id=? AND status='active' AND id!=?",
        (user_id, root['id'], dataset_id or -1))
        if is_under(path, Path(row['path'])) and path != Path(row['path'])]
    parent = max(ancestors, key=lambda item: len(item['path'])) if ancestors else None
    if parent:
        if parent['level'] >= 4:
            raise ValueError('最近的已注册上游数据集已是 L4，不能再注册子数据集；请先调整上游层级或执行完整路径扫描')
        level = parent['level'] + 1
    else:
        if path.parent != Path(root['path']):
            raise ValueError('L1 只能位于数据根目录的一级子目录；请先注册该一级目录及必要的上游数据集')
        level = 1
    if level == 4:
        try:
            with os.scandir(path) as entries:
                has_data_file = False
                for entry in entries:
                    if not entry.is_file(follow_symlinks=False) or not is_data_file(entry.name):
                        raise ValueError('L4 必须是仅包含数据文件的叶子目录，不能包含子目录或其他文件')
                    has_data_file = True
                if not has_data_file:
                    raise ValueError('L4 必须是包含数据文件的叶子目录')
        except OSError as exc:
            raise ValueError(f'无法确认 L4 目录是否为数据文件叶子目录：{exc}') from exc
    old = service.db.one('SELECT path,level FROM datasets WHERE user_id=? AND id=?',
                         (user_id, dataset_id)) if dataset_id else None
    if not old or old['path'] != str(path) or old['level'] != level:
        descendants = service.db.one(
            "SELECT 1 FROM datasets WHERE user_id=? AND root_id=? AND status='active' AND id!=? "
            "AND path LIKE ? ESCAPE '\\' LIMIT 1",
            (user_id, root['id'], dataset_id or -1,
             str(path).replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '/%'))
        if descendants:
            raise ValueError('该目录下已有已注册数据集；为避免破坏现有父子层级，请先处理下游数据集后再注册或修改此目录')
    return {'path': path, 'root_id': root['id'], 'parent_id': parent['id'] if parent else None,
            'level': level}


def save_manual_dataset(service, user_id: int, *, dataset_id: int | None, path: str,
                        name: str, description: str, tags: dict, ai_meta: dict | None = None,
                        root_path: str | None = None,
                        expected_level: int | None = None,
                        expected_parent_id: int | None = None,
                        management_access: bool = False) -> int:
    service._require_catalog_write(management_access)
    context = _context(service, user_id, path, dataset_id, root_path)
    if expected_level is not None and (context['level'] != expected_level or
                                       context['parent_id'] != expected_parent_id):
        raise ValueError('提交后数据集层级发生变化；请重新预览并提交')
    resolved = context['path']
    old = service.dataset(user_id, dataset_id) if dataset_id else None
    if old and old['discovery_source'] != 'manual':
        raise ValueError('只能在此处修改手动注册的数据集')
    if old and old['path'] != str(resolved) and service.db.one(
            'SELECT 1 FROM datasets WHERE user_id=? AND parent_id=? LIMIT 1', (user_id, dataset_id)):
        raise ValueError('该数据集仍有子数据集，不能直接修改路径')
    name = name.strip()[:240]
    if not name:
        raise ValueError('请填写数据集名称')
    schema, _ = load_metadata_spec(service.config)
    profile = _profile(resolved)
    normalized = normalize_tags(schema, tags, profile['formats'])
    source = 'manual+vLLM' if ai_meta else 'manual'
    details = ai_meta or {}
    with service.db.connect() as conn:
        if old:
            conn.execute('''UPDATE datasets SET root_id=?,path=?,name=?,name_zh='',name_source='manual',
                parent_id=?,level=?,formats=?,sample_paths=?,readme_path=?,description=?,tags_json=?,
                metadata_details_json=?,metadata_source=?,metadata_updated_at=CURRENT_TIMESTAMP,
                status='active',updated_at=CURRENT_TIMESTAMP WHERE id=? AND user_id=?''',
                (context['root_id'], str(resolved), name, context['parent_id'], context['level'],
                 json.dumps(profile['formats']), json.dumps(profile['sample_paths']), profile['readme_path'],
                 description.strip(), json.dumps(normalized, ensure_ascii=False),
                 json.dumps(details, ensure_ascii=False), source, dataset_id, user_id))
            if old['path'] != str(resolved):
                conn.execute('''UPDATE datasets SET direct_bytes=0,total_bytes=0,file_count=0,
                    direct_files=0,data_file_count=0,direct_data_files=0,format_bytes_json='{}',
                    directory_created_at=NULL,directory_creation_checked_at=NULL
                    WHERE id=? AND user_id=?''',
                    (dataset_id, user_id))
            return dataset_id
        cursor = conn.execute('''INSERT INTO catalog_datasets(user_id,root_id,path,name,name_source,parent_id,level,
            formats,sample_paths,readme_path,description,tags_json,metadata_details_json,metadata_source,
            metadata_updated_at,discovery_source,status)
            VALUES(?,?,?,?,'manual',?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP,'manual','active')''',
            (user_id, context['root_id'], str(resolved), name, context['parent_id'], context['level'],
             json.dumps(profile['formats']), json.dumps(profile['sample_paths']), profile['readme_path'],
             description.strip(), json.dumps(normalized, ensure_ascii=False),
             json.dumps(details, ensure_ascii=False), source))
        return cursor.lastrowid


def preview_leaf_dataset_level(service, user_id: int, raw_path: str,
                               selected_root: str | None = None, *,
                               confirm_new_root: bool = False) -> dict:
    """Plan a leaf's catalog level without creating roots or dataset records."""
    if not raw_path or not Path(raw_path).is_absolute():
        raise ValueError('请输入数据集目录的绝对路径')
    path = service.resolve_user_path(user_id, raw_path)
    validate_leaf_dataset_directory(path)
    roots = [item for item in service.roots(user_id)
             if item['enabled'] and is_under(path, Path(item['path']))]
    existing = service.db.one('''SELECT id,root_id,parent_id,level FROM datasets
        WHERE user_id=? AND path=?''', (user_id, str(path)))
    if selected_root:
        root_path = str(service.resolve_user_path(user_id, selected_root))
    elif existing:
        old_root = next((item for item in roots if item['id'] == existing['root_id']), None)
        root_path = old_root['path'] if old_root else ''
    else:
        root_path = max((item['path'] for item in roots), key=len, default='')
    if not root_path or not is_under(path, Path(root_path)):
        raise ValueError('请选择包含该目录的已启用数据根目录')
    root = next((item for item in roots if item['path'] == root_path), None)
    new_root = root is None
    if new_root and (Path(root_path) != path.parent or not confirm_new_root):
        raise ValueError('该根目录尚未启用；只有明确确认直接父目录为新根时才能注册为 L1')
    if new_root:
        ancestor_paths = [str(parent) for parent in path.parents]
        ancestor = service.db.one(
            f"SELECT path FROM datasets WHERE user_id=? AND status='active' AND path IN "
            f"({','.join('?' for _ in ancestor_paths)}) LIMIT 1",
            (user_id, *ancestor_paths))
        if ancestor:
            raise ValueError(f"已存在注册父级 {ancestor['path']}；应沿用其数据根目录，不宜新建根目录")
        pattern = (root_path.replace('\\', '\\\\').replace('%', '\\%')
                   .replace('_', '\\_') + '/%')
        sibling = service.db.one("SELECT path FROM datasets WHERE user_id=? AND path LIKE ? ESCAPE '\\' "
                                 "AND path!=? LIMIT 1", (user_id, pattern, str(path)))
        if sibling:
            raise ValueError('直接父目录下已有其他注册数据集；新建数据根可能改变其层级归属')
    if existing:
        if new_root or root['id'] != existing['root_id']:
            raise ValueError('该路径已注册；请选择它当前所属的数据根目录')
        return {'path': str(path), 'root_path': root_path, 'root_id': root['id'],
                'new_root': False, 'parent_id': existing['parent_id'],
                'level': existing['level'], 'existing': True}
    ancestors = [dict(row) for row in service.db.all('''SELECT id,path,level
        FROM datasets WHERE user_id=? AND root_id=? AND status='active' ''',
        (user_id, root['id']))] if root else []
    parent = max((item for item in ancestors if path != Path(item['path'])
                  and is_under(path, Path(item['path']))),
                 key=lambda item: len(item['path']), default=None)
    if parent:
        if parent['level'] >= 4:
            raise ValueError('最近的已注册父级已是 L4，不能继续注册子数据集')
        level = parent['level'] + 1
    elif path.parent == Path(root_path):
        level = 1
    else:
        raise ValueError('所选根目录下缺少已注册父级；请先补齐上游数据集，或明确选择直接父目录作为新根（L1）')
    if level == 4:
        with os.scandir(path) as entries:
            files = list(entries)
        if not files or any(not entry.is_file(follow_symlinks=False)
                            or not is_data_file(entry.name) for entry in files):
            raise ValueError('规划等级为 L4，但目录并非仅含数据文件；请调整父级层级或目录内容')
    return {'path': str(path), 'root_path': root_path,
            'root_id': root['id'] if root else None, 'new_root': new_root,
            'parent_id': parent['id'] if parent else None, 'level': level,
            'existing': False}


def register_leaf_dataset(service, user_id: int, raw_path: str, *,
                          management_access: bool = False,
                          skip_existing: bool = False,
                          selected_root: str | None = None,
                          confirm_new_root: bool = False,
                          cancelled=None) -> int:
    """Register and scan exactly one leaf directory, without touching its files."""
    import time as _time

    service._require_catalog_write(management_access)
    if not raw_path or not Path(raw_path).is_absolute():
        raise ValueError('请输入数据集目录的绝对路径')
    path = service.resolve_user_path(user_id, raw_path)
    validate_leaf_dataset_directory(path)
    plan = preview_leaf_dataset_level(service, user_id, str(path), selected_root,
                                      confirm_new_root=confirm_new_root)
    if is_python_environment_path(path):
        raise ValueError('Python 环境目录不能注册为数据集')
    if cancelled and cancelled():
        raise InterruptedError('任务已暂停或终止')
    existing = service.db.one('SELECT id,status FROM datasets WHERE user_id=? AND path=?',
                              (user_id, str(path)))
    if existing and existing['status'] == 'active' and skip_existing:
        return existing['id']
    node, _ = discover(path, [], _time.monotonic() + service.config.max_scan_seconds,
                       cancelled=cancelled)
    if node.physical_subdirs:
        raise ValueError('扫描期间目录出现子目录；请重新提交叶子目录')
    if not node.data_file_count and not node.readme_path:
        raise ValueError('叶子目录中没有可识别的数据文件或 README')
    if existing:
        dataset_id = existing['id']
    else:
        if plan['new_root']:
            service.add_root(user_id, plan['root_path'])
        dataset_id = save_manual_dataset(service, user_id, dataset_id=None,
                                         path=str(path), name=path.name,
                                         description='', tags={},
                                         root_path=plan['root_path'],
                                         expected_level=plan['level'],
                                         expected_parent_id=plan['parent_id'],
                                         management_access=management_access)
    if cancelled and cancelled():
        raise InterruptedError('任务已暂停或终止')
    with service.db.connect() as conn:
        conn.execute('''UPDATE datasets SET direct_bytes=?,total_bytes=?,file_count=?,direct_files=?,
            data_file_count=?,direct_data_files=?,formats=?,format_bytes_json=?,sample_paths=?,
            readme_path=?,status='active' WHERE id=? AND user_id=?''',
            (node.direct_bytes, node.total_bytes, node.file_count, node.direct_files,
             node.data_file_count, node.direct_data_files,
             json.dumps(sorted(node.formats)), json.dumps(node.format_bytes),
             json.dumps(node.sample_paths), node.readme_path, dataset_id, user_id))
        if not existing:
            conn.execute('UPDATE datasets SET metadata_updated_at=NULL WHERE id=? AND user_id=?',
                         (dataset_id, user_id))
    return dataset_id


def update_registered_dataset_info(service, user_id: int, *, dataset_id: int, path: str,
                                   name: str, name_zh: str = '', description: str | None = None,
                                   management_access: bool = False) -> None:
    """Update user-owned display metadata and, when needed, relocate one registration."""
    service._require_catalog_write(management_access)
    old = service.dataset(user_id, dataset_id)
    context = _context(service, user_id, path, dataset_id)
    resolved = str(context['path'])
    name = name.strip()[:240]
    name_zh = name_zh.strip()[:160]
    if not name:
        raise ValueError('请填写数据集名称')
    path_changed = old['path'] != resolved
    if path_changed and service.db.one(
            'SELECT 1 FROM datasets WHERE user_id=? AND parent_id=? LIMIT 1',
            (user_id, dataset_id)):
        raise ValueError('该数据集仍有子数据集，不能直接修改路径')
    if path_changed:
        for table, title in (('metadata_jobs', '元数据'), ('quality_jobs', '质量识别'),
                             ('content_jobs', '内容识别')):
            if service.db.one(f'''SELECT 1 FROM {table} WHERE dataset_id=?
                                  AND status IN ('pending','running','paused') LIMIT 1''',
                              (dataset_id,)):
                raise ValueError(f'该数据集仍有未结束的{title}任务，请先处理任务再修改路径')
        profile = _profile(context['path'])
    else:
        profile = None
    new_description = old['description'] if description is None else description.strip()
    with service.db.connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('''UPDATE datasets SET root_id=?,path=?,name=?,name_zh=?,name_source='manual',
            parent_id=?,level=?,description=?,status='active',updated_at=CURRENT_TIMESTAMP
            WHERE id=? AND user_id=?''',
            (context['root_id'], resolved, name, name_zh, context['parent_id'], context['level'],
             new_description, dataset_id, user_id))
        if profile is not None:
            conn.execute('''UPDATE datasets SET formats=?,sample_paths=?,readme_path=?,
                direct_bytes=0,total_bytes=0,file_count=0,direct_files=0,data_file_count=0,
                direct_data_files=0,format_bytes_json='{}',directory_created_at=NULL,
                directory_creation_checked_at=NULL WHERE id=? AND user_id=?''',
                (json.dumps(profile['formats']), json.dumps(profile['sample_paths']),
                 profile['readme_path'], dataset_id, user_id))
            conn.execute("UPDATE OR IGNORE group_items SET path=? WHERE path=? AND item_kind='dataset'",
                         (resolved, old['path']))
            conn.execute("DELETE FROM group_items WHERE path=? AND item_kind='dataset'",
                         (old['path'],))


def delete_manual_dataset(service, user_id: int, dataset_id: int, *,
                          management_access: bool = False) -> None:
    service._require_catalog_write(management_access)
    row = service.dataset(user_id, dataset_id)
    if row['discovery_source'] != 'manual':
        raise ValueError('只能删除手动注册的数据集')
    delete_registered_dataset(service, user_id, dataset_id,
                              management_access=management_access)


def delete_registered_dataset(service, user_id: int, dataset_id: int, *,
                              management_access: bool = False) -> None:
    """Remove one registration, never its on-disk files or child registrations."""
    service._require_catalog_write(management_access)
    row = service.dataset(user_id, dataset_id)
    with service.db.connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        for table, title in (('metadata_jobs', '元数据'), ('quality_jobs', '质量识别'),
                             ('content_jobs', '内容识别')):
            if conn.execute(f'''SELECT 1 FROM {table} WHERE dataset_id=?
                AND status IN ('pending','running','paused') LIMIT 1''',
                            (dataset_id,)).fetchone():
                raise ValueError(f'该数据集仍有未结束的{title}任务，请先处理后再删除')
        # Keep child registrations; removing their parent must not cascade-delete them.
        child_ids = [item['id'] for item in conn.execute(
            'SELECT id FROM datasets WHERE user_id=? AND parent_id=?', (user_id, dataset_id))]
        conn.execute('UPDATE datasets SET parent_id=? WHERE user_id=? AND parent_id=?',
                     (row['parent_id'], user_id, dataset_id))
        parent_level = conn.execute('SELECT level FROM datasets WHERE id=? AND user_id=?',
                                    (row['parent_id'], user_id)).fetchone() if row['parent_id'] else None
        def update_levels(child_id: int, level: int) -> None:
            conn.execute('UPDATE datasets SET level=? WHERE id=? AND user_id=?', (level, child_id, user_id))
            for child in conn.execute('SELECT id FROM datasets WHERE user_id=? AND parent_id=?',
                                      (user_id, child_id)):
                update_levels(child['id'], min(4, level + 1))
        for child_id in child_ids:
            update_levels(child_id, min(4, (parent_level['level'] if parent_level else 0) + 1))
        conn.execute("DELETE FROM group_items WHERE path=? AND item_kind='dataset'",
                     (row['path'],))
        conn.execute('DELETE FROM datasets WHERE id=? AND user_id=?', (dataset_id, user_id))


def registered_datasets_under_directory(service, user_id: int, raw_path: str) -> list[dict]:
    if not raw_path.strip() or not Path(raw_path).is_absolute():
        raise ValueError('请输入父级目录的绝对路径')
    directory = service.resolve_user_path(user_id, raw_path, include_blocked=True)
    return [dict(row) for row in service.db.all(
        'SELECT id,name,path,level FROM datasets WHERE user_id=? ORDER BY path', (user_id,))
        if is_under(Path(row['path']), directory)]


def delete_registered_datasets(service, user_id: int, dataset_ids: list[int], *,
                               management_access: bool = False) -> int:
    """Delete selected registrations atomically, preserving unselected descendants."""
    service._require_catalog_write(management_access)
    selected = {int(value) for value in dataset_ids}
    if not selected:
        raise ValueError('请先选择数据集')
    with service.db.connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        visible = {row['id']: dict(row) for row in conn.execute(
            'SELECT id,path FROM datasets WHERE user_id=?', (user_id,))}
        if not selected <= visible.keys():
            raise ValueError('部分数据集不存在或无权访问，请刷新后重试')
        for dataset_id in selected:
            for table, title in (('metadata_jobs', '元数据'), ('quality_jobs', '质量识别'),
                                 ('content_jobs', '内容识别')):
                if conn.execute(f'''SELECT 1 FROM {table} WHERE dataset_id=?
                    AND status IN ('pending','running','paused') LIMIT 1''', (dataset_id,)).fetchone():
                    raise ValueError(f"{visible[dataset_id]['path']} 仍有未结束的{title}任务，请先处理后再删除")
        rows = {row['id']: dict(row) for row in conn.execute(
            'SELECT id,parent_id,level,path FROM catalog_datasets')}
        impacted: set[int] = set()
        for row in sorted(rows.values(), key=lambda item: len(Path(item['path']).parts)):
            if row['id'] in selected:
                continue
            parent_id = row['parent_id']
            while parent_id in selected:
                parent_id = rows[parent_id]['parent_id']
            parent_changed = parent_id != row['parent_id']
            if parent_changed or parent_id in impacted:
                level = min(4, rows[parent_id]['level'] + 1) if parent_id else 1
                conn.execute('UPDATE catalog_datasets SET parent_id=?,level=? WHERE id=?',
                             (parent_id, level, row['id']))
                row['parent_id'], row['level'] = parent_id, level
                impacted.add(row['id'])
        for dataset_id in selected:
            conn.execute("DELETE FROM group_items WHERE path=? AND item_kind='dataset'",
                         (visible[dataset_id]['path'],))
            conn.execute('DELETE FROM catalog_datasets WHERE id=?', (dataset_id,))
    return len(selected)


def build_manual_ai_draft(service, user_id: int, path: str, name: str,
                          group_id: int, dataset_id: int | None = None) -> dict:
    context = _context(service, user_id, path, dataset_id)
    if not group_id:
        raise ValueError('请先选择 Endpoint Group')
    profile = _profile(context['path'])
    draft = {'user_id': user_id, 'root_id': context['root_id'], 'path': str(context['path']),
             'name': name.strip() or context['path'].name, 'level': context['level'],
             'parent_id': context['parent_id'], 'formats': json.dumps(profile['formats']),
             'sample_paths': json.dumps(profile['sample_paths']), 'readme_path': profile['readme_path'],
             'total_bytes': 0, 'file_count': 0}
    schema, prompts = load_metadata_spec(service.config)
    pack = build_input_pack(service.db, service.config, draft)
    if not pack['readme_context'] and not pack['sample_context']:
        raise ValueError('该目录中未找到可读取的 README 或数据样本，无法 AI 构建')
    pack['web_context'] = []
    messages, sent = _messages(schema, prompts, pack,
                               token_budget=metadata_input_token_budget(service.config))
    content, model = group_completion(service.db, service.config, user_id, group_id, messages,
                                      timeout_seconds=service.config.metadata_timeout_seconds)
    parsed = _parse_response(content, schema)
    tags = normalize_tags(schema, parsed['tags'], pack['deterministic_formats'])
    sources = {'path'}
    if sent['readme_context']:
        sources.add('readme')
    if sent['sample_context']:
        sources.add('samples')
    if sent['structure_profile']['fields']:
        sources.add('fields')
    if sent['parent_context']:
        sources.add('parent')
    tags, tag_details = _validated_details(schema, parsed, tags, sent['parent_context'],
                                           tags.get('file_format', []), 200, sources)
    return {'description': str(parsed['description']).strip()[:5000], 'tags': tags,
            'details': {'tag_details': tag_details, 'model_name': model,
                        'endpoint_group_id': group_id, 'schema_version': schema.get('version')}}
