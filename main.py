"""Start with: python main.py --config config.yaml"""

from __future__ import annotations

import argparse
import atexit
import asyncio
import datetime as dt
import secrets
import math
import json
import re

from nicegui import app, ui
from fastapi import HTTPException, Request

from app.config import load_config
from app.database import Database
from app.diagnostics import (LoopDelayProbe, configure_framework_logging,
                             logger as diagnostic_logger)
from app.pdf_preview import pdf_preview_response
from app.services import PlatformService
from app.registration_workflows import run_workflow
from app.ui_common import auth_page, current_user
from app.ui_explorer import explorer_page
from app.ui_dataset_exploration import dataset_exploration_page
from app.ui_sql_exploration import sql_exploration_page
from app.ui_dataset_comparison import dataset_comparison_page
from app.ui_operations import configuration_page
from app.ui_recognition import recognition_page
from app.ui_quality_recognition import quality_recognition_page
from app.ui_content_recognition import content_recognition_page
from app.ui_user_management import user_management_page
from app.ui_automation import automation_page
from app.ui_pages import dashboard_page, dataset_detail_page, search_page


def launch():
    configure_framework_logging()
    parser = argparse.ArgumentParser(description='数阁平台')
    parser.add_argument('--config', default='config.yaml', help='YAML 配置文件')
    args = parser.parse_args()
    config = load_config(args.config)
    database = Database(config.database, in_memory=config.database_mode == 'memory',
                        local_path=config.local_database,
                        snapshot_path=config.snapshot_database)
    service = PlatformService(database, config)
    service.recover_interrupted_metadata_jobs()
    service.recover_interrupted_quality_jobs()
    service.recover_interrupted_content_jobs()
    with service.db.connect() as conn:
        conn.execute("""UPDATE registration_workflows SET status='pending',
            updated_at=CURRENT_TIMESTAMP WHERE status='running'""")
        conn.execute("""UPDATE registration_workflows SET status='paused',
            updated_at=CURRENT_TIMESTAMP WHERE status='pausing'""")
        conn.execute("""UPDATE registration_workflows SET status='terminated',
            finished_at=CURRENT_TIMESTAMP,updated_at=CURRENT_TIMESTAMP
            WHERE status='terminating'""")
    if database.in_memory or database.local_path is not None:
        database.snapshot()  # Persist migrations and recovered jobs before accepting requests.
        atexit.register(database.snapshot, final=True)

        async def periodic_snapshot():
            try:
                await asyncio.to_thread(database.snapshot)
            except Exception:
                diagnostic_logger.exception('数据库定时快照失败；继续使用上次成功快照')

        async def final_snapshot():
            try:
                await asyncio.to_thread(database.snapshot, final=True)
            except Exception:
                diagnostic_logger.exception('数据库最终快照失败；退出钩子将再次尝试')

        app.timer(config.snapshot_interval_seconds, periodic_snapshot)
        app.on_shutdown(final_snapshot)
    if config.read_replica_enabled and database.local_path is not None:
        database.start_read_replica(config.read_replica_interval_seconds)
        app.on_shutdown(database.close_read_replica)
    secret_path = config.project_dir / 'data' / 'storage_secret'
    secret_path.parent.mkdir(parents=True, exist_ok=True)
    if not secret_path.exists():
        secret_path.write_text(secrets.token_urlsafe(48), encoding='utf-8')
        secret_path.chmod(0o600)
    storage_secret = secret_path.read_text(encoding='utf-8').strip()

    @ui.page('/')
    def index():
        auth_page(service)

    @ui.page('/dashboard')
    def dashboard():
        dashboard_page(service)

    @ui.page('/registry')
    def registry():
        recognition_page(service)

    @ui.page('/automation')
    def automation():
        automation_page(service)

    @ui.page('/quality-recognition')
    def quality_recognition():
        quality_recognition_page(service)

    @ui.page('/content-recognition')
    def content_recognition():
        content_recognition_page(service)

    @ui.page('/directory')
    def directory(view: str = 'dataset', dimension: str | None = None, tag: str | None = None):
        explorer_page(service, initial_view=view, initial_dimension=dimension, initial_tag=tag)

    @app.get('/api/raw-pdf')
    async def raw_pdf(path: str):
        user = current_user(service)
        if user is None:
            raise HTTPException(status_code=401, detail='请先登录')
        return pdf_preview_response(service, user['id'], path)

    @app.post('/api/navigation-timing')
    async def navigation_timing(request: Request):
        origin = request.headers.get('origin')
        if origin and origin != str(request.base_url).rstrip('/'):
            raise HTTPException(status_code=403, detail='Origin 不匹配')
        if int(request.headers.get('content-length') or 0) > 1024:
            raise HTTPException(status_code=413, detail='日志请求过大')
        raw = await request.body()
        if len(raw) > 1024:
            raise HTTPException(status_code=413, detail='日志请求过大')
        try:
            payload = json.loads(raw)
        except (ValueError, UnicodeDecodeError) as exc:
            raise HTTPException(status_code=400, detail='日志格式无效') from exc
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail='日志格式无效')
        trace_id, route, stage = (payload.get(key) for key in ('id', 'route', 'stage'))
        elapsed = payload.get('elapsed_ms')
        allowed_routes = {'/dashboard', '/directory', '/datasets', '/sql-exploration',
                          '/details', '/comparison', '/details/current', '/registry',
                          '/quality-recognition', '/content-recognition', '/configuration',
                          '/automation', '/user-management'}
        if (not isinstance(trace_id, str) or not re.fullmatch(r'[A-Za-z0-9.-]{1,80}', trace_id) or
                route not in allowed_routes or
                stage not in {'start', 'iframe_load', 'client_ready', 'activated', 'timeout'} or
                not isinstance(elapsed, (int, float)) or not math.isfinite(elapsed) or
                not 0 <= elapsed <= 120_000):
            raise HTTPException(status_code=400, detail='日志字段无效')
        diagnostic_logger.info('导航耗时 trace=%s route=%s stage=%s elapsed_ms=%d',
                               trace_id, route, stage, round(elapsed))
        return {'ok': True}

    @ui.page('/datasets')
    def datasets():
        dataset_exploration_page(service)

    @ui.page('/sql-exploration')
    def sql_exploration():
        sql_exploration_page(service)

    @ui.page('/details')
    def details(dataset: int | None = None):
        if dataset is not None:
            ui.navigate.to(f'/details/{dataset}')
            return
        search_page(service)

    @ui.page('/comparison')
    def comparison():
        dataset_comparison_page(service)

    @ui.page('/details/current')
    def current_detail():
        dataset_detail_page(service, app.storage.user.get('last_dataset_id'))

    @ui.page('/details/{dataset_id}')
    def detail(dataset_id: int, tab: str | None = None):
        dataset_detail_page(service, dataset_id, initial_tab=tab)

    @ui.page('/metadata')
    def metadata():
        ui.navigate.to('/registry#metadata-section')

    @ui.page('/configuration')
    def configuration():
        configuration_page(service)

    @ui.page('/user-management')
    def user_management():
        user_management_page(service)

    @ui.page('/explorer')
    def legacy_explorer():
        ui.navigate.to('/directory')

    @ui.page('/search')
    def legacy_search(dataset: int | None = None):
        ui.navigate.to(f'/details/{dataset}' if dataset else '/details')

    @ui.page('/settings')
    def legacy_settings():
        ui.navigate.to('/metadata')

    async def scheduled_scan():
        rows = await asyncio.to_thread(service.db.all, 'SELECT * FROM automation_settings WHERE enabled=1')
        now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
        for row in rows:
            last = row['last_run_at']
            if last:
                try:
                    age = (now - dt.datetime.fromisoformat(last)).total_seconds()
                except ValueError:
                    age = float('inf')
                if age < row['interval_seconds']:
                    continue
            def mark_started():
                with service.db.connect() as conn:
                    conn.execute('UPDATE automation_settings SET last_run_at=CURRENT_TIMESTAMP,last_error=NULL WHERE user_id=?',
                                 (row['user_id'],))

            await asyncio.to_thread(mark_started)
            try:
                result = await asyncio.to_thread(service.scan, row['user_id'], bool(row['scan_use_llm']),
                                                 row['scan_llm_group_id'], bool(row['scan_skip_existing']),
                                                 bool(row['scan_llm_detect']), row['scan_llm_concurrency'],
                                                 management_access=True)
                errors = [item['error'] for item in result if item.get('error')]
                if errors:
                    raise RuntimeError('；'.join(errors[:3]))
                if row['metadata_after_scan']:
                    await asyncio.to_thread(
                        service.enqueue_metadata, row['user_id'],
                        force=row['metadata_mode'] == 'full',
                        keep_snapshot=row['metadata_mode'] == 'full',
                        group_id=row['metadata_llm_group_id'],
                        concurrency=row['metadata_llm_concurrency'],
                        management_access=True)
            except Exception as exc:
                def mark_failed():
                    with service.db.connect() as conn:
                        conn.execute('UPDATE automation_settings SET last_error=? WHERE user_id=?',
                                     (str(exc)[:1000], row['user_id']))

                await asyncio.to_thread(mark_failed)

    async def process_job():
        await asyncio.to_thread(service.dispatch_metadata_jobs)
        await asyncio.to_thread(service.dispatch_quality_jobs)
        await asyncio.to_thread(service.dispatch_content_jobs)

    active_workflows: dict[int, asyncio.Task] = {}
    workflow_schedule_lock = asyncio.Lock()

    async def process_workflows():
        async with workflow_schedule_lock:
            for workflow_id, running in list(active_workflows.items()):
                if running.done():
                    active_workflows.pop(workflow_id, None)
                    try:
                        running.result()
                    except Exception:
                        diagnostic_logger.exception('一键注册识别任务异常 id=%s', workflow_id)
                        with service.db.connect() as conn:
                            conn.execute("""UPDATE registration_workflows SET status='failed',
                                error='任务执行异常，请查看服务日志',finished_at=CURRENT_TIMESTAMP
                                WHERE id=? AND status NOT IN ('done','terminated')""", (workflow_id,))
            rows = await asyncio.to_thread(service.db.all,
                "SELECT id FROM registration_workflows WHERE status='pending' ORDER BY id LIMIT 20")
            for row in rows:
                if row['id'] not in active_workflows:
                    active_workflows[row['id']] = asyncio.create_task(run_workflow(service, row['id']))

    app.timer(30, scheduled_scan)
    app.timer(3, process_job)
    app.timer(2, process_workflows)
    loop_probe = LoopDelayProbe()
    app.timer(2, loop_probe.tick)
    diagnostic_logger.info('服务开始启动 host=%s port=%s', config.host, config.port)
    ui.run(host=config.host, port=config.port, title='数阁平台',
           storage_secret=storage_secret, reload=False, show=False,
           show_welcome_message=False)


if __name__ == '__main__':
    launch()
