"""Read-only batch history for the four long-running recognition workflows."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING

from nicegui import ui

from .ui_common import label

if TYPE_CHECKING:
    from .services import PlatformService


JOB_TABLES = {'metadata': 'metadata_jobs', 'quality': 'quality_jobs',
              'content': 'content_jobs'}
STATUS_LABELS = {'running': '运行中', 'pending': '等待中', 'paused': '已暂停',
                 'done': '已完成', 'failed': '失败', 'terminated': '已终止',
                 'partial': '部分失败', 'error': '失败', 'interrupted': '已中断'}


def _summary(row: dict) -> dict:
    total = int(row['total'])
    counts = {status: int(row[status]) for status in
              ('pending', 'running', 'paused', 'done', 'failed', 'terminated')}
    if counts['running'] or counts['pending']:
        status = 'running'
    elif counts['paused']:
        status = 'paused'
    elif counts['terminated']:
        status = 'terminated'
    elif counts['failed']:
        status = 'partial' if counts['done'] else 'failed'
    else:
        status = 'done'
    row.update(counts, total=total, status=status,
               finished_at=row['last_finished_at'] if status not in {'running', 'paused'} else None)
    return row


def batch_list(service: PlatformService, user_id: int, kind: str,
               *, limit: int = 20, offset: int = 0) -> list[dict]:
    limit = max(1, min(int(limit), 100))
    offset = max(0, int(offset))
    if kind == 'scan':
        batches = []
        checkpoint = service.db.one(
            'SELECT payload_json,status,updated_at FROM scan_checkpoints WHERE user_id=?', (user_id,))
        active_scan_id = None
        if checkpoint:
            state = json.loads(checkpoint['payload_json'])
            active_scan_id = state.get('scan_id')
            results = state.get('results', [])
            phase = service.scan_status(user_id).get('phase')
            status = ('paused' if phase in {'paused', 'pausing'} else
                      'interrupted' if phase in {'idle', 'interrupted', 'error'} else 'running')
            batches.append({'id': 'active', 'started_at': state.get('started_at') or checkpoint['updated_at'],
                            'finished_at': None, 'terminated_at': None,
                            'status': status,
                            'total': len(state.get('roots', [])), 'done': sum(not r.get('error') for r in results),
                            'failed': sum(bool(r.get('error')) for r in results),
                            'pending': max(0, len(state.get('roots', [])) - len(results) - 1),
                            'running': int(status == 'running'), 'paused': int(status == 'paused'),
                            'terminated': 0})
        active_on_page = bool(checkpoint) and offset == 0
        reports = service.db.all('''WITH latest AS (
            SELECT MAX(id) AS id FROM scan_reports WHERE user_id=?
              AND (? IS NULL OR json_extract(payload_json,'$.scan_id')!=?)
            GROUP BY json_extract(payload_json,'$.scan_id')
        ) SELECT r.id,r.started_at,r.finished_at,r.status,r.payload_json
            FROM scan_reports r JOIN latest ON latest.id=r.id
            ORDER BY r.id DESC LIMIT ? OFFSET ?''',
            (user_id, active_scan_id, active_scan_id,
             limit - int(active_on_page), max(0, offset - int(bool(checkpoint)))))
        for report in reports:
            payload = json.loads(report['payload_json'])
            batches.append({'id': report['id'], 'started_at': report['started_at'],
                            'finished_at': report['finished_at'],
                            'terminated_at': report['finished_at'] if report['status'] == 'terminated' else None,
                            'status': report['status'], 'total': len(payload.get('roots', [])),
                            'done': sum(not r.get('error') for r in payload.get('roots', [])),
                            'failed': payload.get('error_count', 0), 'pending': 0, 'running': 0,
                            'paused': 0, 'terminated': int(report['status'] == 'terminated')})
        return batches
    if kind not in JOB_TABLES:
        raise ValueError('任务类型无效')
    table = JOB_TABLES[kind]
    batch_key = 'COALESCE(j.batch_id,-j.id)' if kind == 'content' else 'j.batch_id'
    rows = service.db.all(f'''SELECT {batch_key} AS id, MIN(j.created_at) AS started_at,
        MAX(j.finished_at) AS last_finished_at,
        MAX(CASE WHEN j.status='terminated' THEN j.finished_at END) AS terminated_at,
        COUNT(*) AS total,
        SUM(j.status='pending') AS pending, SUM(j.status='running') AS running,
        SUM(j.status='paused') AS paused, SUM(j.status='done') AS done,
        SUM(j.status='failed') AS failed, SUM(j.status='terminated') AS terminated
        FROM {table} j WHERE j.user_id=? AND {batch_key} IS NOT NULL
        GROUP BY {batch_key} ORDER BY MAX(j.id) DESC LIMIT ? OFFSET ?''',
        (user_id, limit, offset))
    return [_summary(dict(row)) for row in rows]


def batch_items(service: PlatformService, user_id: int, kind: str, batch_id: int | str,
                *, statuses: list[str] | None = None, limit: int = 100,
                offset: int = 0) -> list[dict]:
    chosen = set(statuses or [])
    if chosen - {'pending', 'running', 'paused', 'done', 'failed', 'terminated'}:
        raise ValueError('任务状态筛选无效')
    if kind == 'scan':
        if batch_id == 'active':
            checkpoint = service.db.one('SELECT payload_json,status FROM scan_checkpoints WHERE user_id=?',
                                        (user_id,))
            if not checkpoint:
                return []
            state = json.loads(checkpoint['payload_json'])
            roots, results = state.get('roots', []), state.get('results', [])
            index = int(state.get('next_root_index', 0))
            phase = service.scan_status(user_id).get('phase')
            rows = []
            for position, root in enumerate(roots):
                result = results[position] if position < len(results) else None
                status = ('failed' if result.get('error') else 'done') if result else (
                    'paused' if phase in {'paused', 'pausing', 'interrupted', 'error'} and position == index else
                    'running' if phase in {'scanning', 'screening', 'naming', 'terminating'} and position == index else
                    'pending')
                rows.append({'name': root['path'], 'status': status,
                             'stage': '根目录扫描', 'error': result.get('error') if result else None})
        else:
            report = service.db.one('SELECT payload_json FROM scan_reports WHERE user_id=? AND id=?',
                                    (user_id, int(batch_id)))
            if not report:
                return []
            rows = [{'name': result.get('root', ''),
                     'status': 'failed' if result.get('error') else 'done',
                     'stage': f"识别 {result.get('datasets', 0)} 个数据集",
                     'error': result.get('error')} for result in json.loads(report['payload_json']).get('roots', [])]
        return [row for row in rows if not chosen or row['status'] in chosen][offset:offset + limit]
    if kind not in JOB_TABLES:
        raise ValueError('任务类型无效')
    table = JOB_TABLES[kind]
    batch_key = 'COALESCE(j.batch_id,-j.id)' if kind == 'content' else 'j.batch_id'
    clause = f" AND j.status IN ({','.join('?' for _ in chosen)})" if chosen else ''
    rows = service.db.all(f'''SELECT j.id,j.status,j.stage,j.error,j.started_at,j.finished_at,
        COALESCE(NULLIF(d.name_zh,''),NULLIF(d.name,''),'已删除数据集') AS name,d.path
        FROM {table} j LEFT JOIN datasets d ON d.id=j.dataset_id AND d.user_id=j.user_id
        WHERE j.user_id=? AND {batch_key}=?{clause} ORDER BY j.id LIMIT ? OFFSET ?''',
        (user_id, int(batch_id), *sorted(chosen), min(int(limit), 100), max(0, int(offset))))
    return [dict(row) for row in rows]


def batch_progress_section(service: PlatformService, user_id: int, kind: str):
    """Build a paged batch list; opening a batch loads its child tasks on demand."""
    page = {'offset': 0}
    with ui.expansion('任务进度 · 批次列表', icon='pending_actions', value=False).classes(
            'w-full border border-slate-200 rounded-lg') as expansion:
        with ui.row().classes('items-center gap-2 px-2 pt-2'):
            refresh = ui.button('刷新批次', icon='refresh').props('flat dense no-caps')
            previous = ui.button('上一页').props('flat dense no-caps')
            following = ui.button('下一页').props('flat dense no-caps')
        holder = ui.column().classes('w-full gap-2 px-2 pb-2')

    async def render():
        if not expansion.value:
            return
        rows = await asyncio.to_thread(batch_list, service, user_id, kind,
                                       limit=20, offset=page['offset'])
        holder.clear()
        previous.set_enabled(page['offset'] > 0)
        following.set_enabled(len(rows) == 20)
        with holder:
            if not rows:
                label('暂无任务批次', 'tiny soft')
            for batch in rows:
                ended = batch['finished_at'] or '—'
                terminated = batch['terminated_at'] or '—'
                with ui.expansion(f"批次 #{batch['id']} · {STATUS_LABELS.get(batch['status'], batch['status'])} · "
                                  f"开始 {batch['started_at']} · 结束 {ended}",
                                  icon='inventory_2').classes('w-full border rounded-lg') as detail:
                    label(f"终止时间：{terminated} · 完成 {batch['done']}/{batch['total']} · "
                          f"失败 {batch['failed']} · 运行 {batch['running']} · 等待 {batch['pending']} · "
                          f"暂停 {batch['paused']}", 'tiny soft')
                    with ui.row().classes('items-center gap-2'):
                        running = ui.checkbox('running', value=False).props('dense')
                        pending = ui.checkbox('pending', value=False).props('dense')
                    children = ui.column().classes('w-full gap-1')

                    async def load_children(_=None, target=children, current=batch['id'],
                                            run=running, wait=pending, offset=0):
                        selected = [status for status, checked in
                                    (('running', run.value), ('pending', wait.value)) if checked]
                        jobs = await asyncio.to_thread(
                            batch_items, service, user_id, kind, current,
                            statuses=selected, offset=offset)
                        if offset == 0:
                            target.clear()
                        with target:
                            for job in jobs:
                                label(f"{job.get('name') or job.get('path') or '任务'} · "
                                      f"{STATUS_LABELS.get(job['status'], job['status'])} · "
                                      f"{job.get('stage') or ''}", 'text-xs')
                                if job.get('error'):
                                    label(job['error'], 'tiny text-red-700')
                            if len(jobs) == 100:
                                more_button = ui.button('加载更多子任务', icon='expand_more').props(
                                    'flat dense no-caps')

                                async def load_more():
                                    more_button.delete()
                                    await load_children(offset=offset + 100)

                                more_button.on_click(load_more)

                    detail.on('show', load_children)
                    running.on_value_change(load_children)
                    pending.on_value_change(load_children)
                    ui.button('刷新明细', icon='refresh', on_click=load_children).props(
                        'flat dense no-caps')

    refresh.on_click(render)
    expansion.on('show', lambda _: render())

    async def previous_page():
        page['offset'] = max(0, page['offset'] - 20)
        await render()

    async def next_page():
        page['offset'] += 20
        await render()

    previous.on_click(previous_page)
    following.on_click(next_page)
    return render
