"""Persistent directory-scoped registration workflow records and controls."""

from __future__ import annotations

import json
import asyncio
from pathlib import Path

from .manual_datasets import preview_leaf_dataset_level, register_leaf_dataset
from .diagnostics import logger as diagnostic_logger
from .scanner import is_under, validate_leaf_dataset_directory


STAGES = ('scan', 'metadata', 'content', 'quality')


def submit_workflow(service, user_id: int, path: str, stages: list[str],
                    options: dict, *, management_access: bool = False) -> int:
    service._require_catalog_write(management_access)
    if not path or not Path(path).is_absolute():
        raise ValueError('请输入叶子数据集目录的绝对路径')
    resolved = service.resolve_user_path(user_id, path)
    validate_leaf_dataset_directory(resolved)
    if not stages or len(stages) != len(set(stages)) or any(stage not in STAGES for stage in stages):
        raise ValueError('请选择至少一个有效且不重复的识别节点')
    stages = [stage for stage in STAGES if stage in stages]
    if 'scan' in stages:
        catalog = options.get('catalog') or {}
        if not catalog.get('root_path'):
            raise ValueError('请先选择数据根目录并预览层级')
        preview_leaf_dataset_level(service, user_id, str(resolved),
                                   catalog.get('root_path'),
                                   confirm_new_root=bool(catalog.get('confirm_new_root')))
    with service.db.connect() as conn:
        active = conn.execute('''SELECT id FROM registration_workflows
            WHERE user_id=? AND path=? AND status IN ('pending','running','pausing','paused','terminating')
            LIMIT 1''', (user_id, str(resolved))).fetchone()
        if active:
            raise ValueError(f'该叶子目录已有未结束的一键任务 #{active["id"]}')
        cursor = conn.execute('''INSERT INTO registration_workflows
            (user_id,path,stages_json,options_json) VALUES(?,?,?,?)''',
            (user_id, str(resolved), json.dumps(stages),
             json.dumps(options, ensure_ascii=False)))
        return cursor.lastrowid


def workflow_rows(service, user_id: int, limit: int = 50) -> list[dict]:
    rows = service.db.all('''SELECT * FROM registration_workflows
        WHERE user_id=? ORDER BY id DESC LIMIT ?''', (user_id, max(1, min(limit, 100))))
    return [dict(row) for row in rows]


def control_workflow(service, user_id: int, workflow_id: int, action: str) -> bool:
    if action not in {'pause', 'resume', 'terminate'}:
        raise ValueError('未知的一键任务操作')
    with service.db.connect() as conn:
        row = conn.execute('''SELECT status FROM registration_workflows
            WHERE id=? AND user_id=?''', (workflow_id, user_id)).fetchone()
        if not row:
            raise ValueError('一键任务不存在')
        status = row['status']
        if action == 'pause' and status in {'pending', 'running'}:
            new_status = 'paused' if status == 'pending' else 'pausing'
        elif action == 'resume' and status == 'paused':
            new_status = 'pending'
        elif action == 'terminate' and status in {'pending', 'running', 'pausing', 'paused'}:
            new_status = 'terminated' if status in {'pending', 'paused'} else 'terminating'
        else:
            return False
        conn.execute('''UPDATE registration_workflows SET status=?,updated_at=CURRENT_TIMESTAMP,
            finished_at=CASE WHEN ?='terminated' THEN CURRENT_TIMESTAMP ELSE finished_at END
            WHERE id=? AND user_id=?''', (new_status, new_status, workflow_id, user_id))
        if new_status in {'pausing', 'terminating', 'terminated', 'paused'}:
            stop_action = 'pause' if action == 'pause' else 'terminate'
            for table in ('metadata_jobs', 'content_jobs', 'quality_jobs'):
                terminal = 'paused' if action == 'pause' else 'terminated'
                conn.execute(f'''UPDATE {table} SET status=?,cancel_requested=1,stop_action=?
                    WHERE workflow_id=? AND user_id=? AND status='pending' ''',
                    (terminal, stop_action, workflow_id, user_id))
                conn.execute(f'''UPDATE {table} SET cancel_requested=1,stop_action=?
                    WHERE workflow_id=? AND user_id=? AND status='running' ''',
                    (stop_action, workflow_id, user_id))
        elif action == 'resume':
            for table in ('metadata_jobs', 'content_jobs', 'quality_jobs'):
                conn.execute(f'''UPDATE {table} SET status='pending',cancel_requested=0,
                    stop_action=NULL,error=NULL,finished_at=NULL
                    WHERE workflow_id=? AND user_id=? AND status='paused' ''',
                    (workflow_id, user_id))
        for jobs, batches in (('metadata_jobs', 'metadata_batches'),
                              ('quality_jobs', 'quality_batches')):
            conn.execute(f'''UPDATE {batches} SET remaining=(
                SELECT COUNT(*) FROM {jobs} job WHERE job.batch_id={batches}.id
                AND job.status IN ('pending','running','paused'))
                WHERE id IN (SELECT DISTINCT batch_id FROM {jobs}
                    WHERE workflow_id=? AND user_id=?)''', (workflow_id, user_id))
        return True


def _job_state(service, workflow_id: int, stage: str) -> dict[str, int]:
    table = {'metadata': 'metadata_jobs', 'content': 'content_jobs',
             'quality': 'quality_jobs'}[stage]
    return {row['status']: row['n'] for row in service.db.all(
        f'SELECT status,COUNT(*) AS n FROM {table} WHERE workflow_id=? GROUP BY status',
        (workflow_id,))}


def _workflow(service, workflow_id: int) -> dict | None:
    row = service.db.one('SELECT * FROM registration_workflows WHERE id=?', (workflow_id,))
    return dict(row) if row else None


def _claim_stage(service, workflow_id: int) -> bool:
    with service.db.connect() as conn:
        return bool(conn.execute('''UPDATE registration_workflows
            SET status='running',stage_status='running',
                started_at=COALESCE(started_at,CURRENT_TIMESTAMP),
                updated_at=CURRENT_TIMESTAMP
            WHERE id=? AND status IN ('pending','running')''',
            (workflow_id,)).rowcount)


def _finish_stage(service, workflow_id: int, next_index: int, summaries: dict) -> bool:
    with service.db.connect() as conn:
        return bool(conn.execute('''UPDATE registration_workflows
            SET stage_index=?,stage_status='done',stage_summary_json=?,
                updated_at=CURRENT_TIMESTAMP
            WHERE id=? AND status='running' ''',
            (next_index, json.dumps(summaries, ensure_ascii=False), workflow_id)).rowcount)


def _complete(service, workflow_id: int, status: str) -> None:
    with service.db.connect() as conn:
        conn.execute('''UPDATE registration_workflows SET status=?,stage_status='done',
            finished_at=CURRENT_TIMESTAMP,updated_at=CURRENT_TIMESTAMP
            WHERE id=? AND status IN ('pending','running')''', (status, workflow_id))


def _settle_stop(service, workflow_id: int, current: str) -> None:
    target = 'paused' if current == 'pausing' else 'terminated'
    with service.db.connect() as conn:
        conn.execute('''UPDATE registration_workflows SET status=?,
            finished_at=CASE WHEN ?='terminated' THEN CURRENT_TIMESTAMP ELSE finished_at END,
            updated_at=CURRENT_TIMESTAMP WHERE id=? AND status=?''',
            (target, target, workflow_id, current))


async def run_workflow(service, workflow_id: int) -> None:
    """Run selected stages; each queued recognition job is owned by this workflow."""
    while True:
        task = await asyncio.to_thread(_workflow, service, workflow_id)
        if not task or task['status'] in {'terminated', 'done', 'partial', 'paused', 'failed'}:
            return
        if task['status'] in {'pausing', 'terminating'}:
            await asyncio.to_thread(_settle_stop, service, workflow_id, task['status'])
            return
        stages = json.loads(task['stages_json'])
        index = task['stage_index']
        if index >= len(stages):
            summaries = json.loads(task['stage_summary_json'])
            final_status = 'partial' if any(item.get('failed') for item in summaries.values()) else 'done'
            await asyncio.to_thread(_complete, service, workflow_id, final_status)
            return
        stage = stages[index]
        options = json.loads(task['options_json']).get(stage, {})
        summaries = json.loads(task['stage_summary_json'])
        diagnostic_logger.info('一键注册识别节点开始 workflow=%s user=%s stage=%s path=%s',
                               workflow_id, task['user_id'], stage, task['path'])
        if not await asyncio.to_thread(_claim_stage, service, workflow_id):
            continue
        try:
            if stage == 'scan':
                scan_state = await asyncio.to_thread(service.scan_status, task['user_id'])
                root = scan_state.get('root') or ''
                overlapping = scan_state.get('phase') in {
                    'scanning', 'screening', 'naming', 'pausing', 'terminating'} and (
                    not root or is_under(Path(task['path']), Path(root)))
                if overlapping:
                    counts = {'skipped': 1, 'reason': '独立路径扫描正在处理该目录'}
                else:
                    stopped = lambda: (_workflow(service, workflow_id) or {}).get('status') in {
                        'pausing', 'paused', 'terminating', 'terminated'}
                    dataset_id = await asyncio.to_thread(
                        register_leaf_dataset, service, task['user_id'], task['path'],
                        management_access=True,
                        skip_existing=bool(options.get('skip_existing')),
                        selected_root=(json.loads(task['options_json']).get('catalog') or {}).get('root_path'),
                        confirm_new_root=bool((json.loads(task['options_json']).get('catalog') or {}).get('confirm_new_root')),
                        cancelled=stopped)
                    counts = {'done': 1, 'dataset_id': dataset_id}
            else:
                dataset = await asyncio.to_thread(service.db.one,
                    'SELECT id FROM datasets WHERE user_id=? AND path=? AND status=\'active\'',
                    (task['user_id'], task['path']))
                if not dataset:
                    counts = {'skipped': 1, 'reason': '目录尚未注册为数据集'}
                else:
                    counts = await _run_recognition_stage(service, task, stage,
                                                          dataset['id'], options)
            current = await asyncio.to_thread(_workflow, service, workflow_id)
            if current['status'] in {'pausing', 'paused', 'terminating', 'terminated'}:
                continue
            summaries[stage] = counts
        except Exception as exc:
            diagnostic_logger.exception('一键注册识别节点失败 workflow=%s stage=%s path=%s',
                                        workflow_id, stage, task['path'])
            current = await asyncio.to_thread(_workflow, service, workflow_id)
            if current and current['status'] in {'pausing', 'terminating'}:
                continue
            summaries[stage] = {'failed': 1, 'error': str(exc)[:1000]}
        if not await asyncio.to_thread(_finish_stage, service, workflow_id,
                                       index + 1, summaries):
            continue
        diagnostic_logger.info('一键注册识别节点结束 workflow=%s stage=%s summary=%s',
                               workflow_id, stage, summaries[stage])


async def _run_recognition_stage(service, task: dict, stage: str,
                                 dataset_id: int, options: dict) -> dict:
    workflow_id = task['id']
    counts = await asyncio.to_thread(_job_state, service, workflow_id, stage)
    if not counts:
        table = {'metadata': 'metadata_jobs', 'content': 'content_jobs',
                 'quality': 'quality_jobs'}[stage]
        active = await asyncio.to_thread(service.db.one,
            f'''SELECT 1 FROM {table}
                WHERE user_id=? AND dataset_id=? AND status IN ('pending','running','paused')
                LIMIT 1''', (task['user_id'], dataset_id))
        if active:
            return {'skipped': 1, 'reason': '同目录同阶段已有运行中的任务'}
        group_id = options.get('group_id')
        if stage == 'metadata':
            queued = await asyncio.to_thread(service.enqueue_metadata,
                task['user_id'], [dataset_id], force=bool(options.get('force')),
                group_id=group_id, concurrency=options.get('concurrency'),
                workflow_id=workflow_id, management_access=True)
        elif stage == 'content':
            report = await asyncio.to_thread(service.enqueue_content_recognition,
                task['user_id'], group_id, [dataset_id],
                sample_limit=int(options.get('sample_limit', 5000)),
                sampling_method=options.get('sampling_method', 'file_prefix'),
                task_concurrency=int(options.get('concurrency', 1)),
                workflow_id=workflow_id, management_access=True)
            queued = report['queued']
        else:
            report = await asyncio.to_thread(service.enqueue_propella_quality,
                task['user_id'], group_id, [dataset_id],
                sample_limit=int(options.get('sample_limit', 100000)),
                sampling_method=options.get('sampling_method', 'file_prefix'),
                concurrency=int(options.get('concurrency', 1)),
                workflow_id=workflow_id, management_access=True)
            queued = report['queued']
        if not queued:
            return {'skipped': 1, 'reason': '没有需要识别的数据集'}
    while True:
        counts = await asyncio.to_thread(_job_state, service, workflow_id, stage)
        if not any(counts.get(status) for status in ('pending', 'running', 'paused')):
            return counts
        task_state = await asyncio.to_thread(_workflow, service, workflow_id)
        if task_state['status'] in {'pausing', 'terminating'} and not any(
                counts.get(status) for status in ('pending', 'running')):
            return counts
        await asyncio.sleep(1)
