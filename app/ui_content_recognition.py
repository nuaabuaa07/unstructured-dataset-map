"""Content field profiling task configuration and progress."""

from __future__ import annotations

import asyncio

from nicegui import ui

from .content_fields import MAX_SAMPLE
from .quality_recognition import quality_dataset_options
from .services import PlatformService
from .ui_common import has_management_access, label, shell
from .task_progress import batch_progress_section


def content_recognition_page(service: PlatformService) -> None:
    user, main = shell(
        service,
        '/content-recognition',
        '内容识别',
        '抽样发现字段维度，并统计数据集中的内容分布。',
    )
    if not user:
        return

    uid = user['id']
    page_client = ui.context.client
    groups = service.endpoint_groups(uid)
    group_options = {group['id']: f"{group['name']} · {group['model']}" for group in groups}
    candidates = service.quality_eligible_datasets(uid)

    with main:
        label('字段维度分布', 'text-xl font-semibold mt-7')
        label('抽取结构化记录，识别可聚合字段；结果在数据集详情的“内容/样本”中查看。', 'tiny soft')
        with ui.column().classes('surface w-full p-5 mt-4 gap-4'):
            group = ui.select(group_options, value=next(iter(group_options), None),
                              label='Endpoint Group').props('outlined dense clearable').classes('w-80 max-w-full')
            with ui.row().classes('w-full items-center gap-3 flex-wrap'):
                method = ui.select({'file_prefix': '随机文件前缀抽样（较快）',
                                    'bottom_k': 'Bottom-K 哈希抽样（扫描全部记录）'},
                                   value='file_prefix', label='抽样方法').props('outlined dense').classes('w-80')
                sample_limit = ui.number('每个数据集抽样条数', value=5000, min=1,
                                         max=MAX_SAMPLE, precision=0).props('outlined dense').classes('w-48')
                task_concurrency = ui.number('任务并发度', value=1, min=1,
                    max=service.config.max_llm_concurrency, step=1, precision=0).props(
                        'outlined dense').classes('w-40')
            label(f'最多同时处理 {service.config.max_llm_concurrency} 个内容任务；'
                  '每个任务内部的 Endpoint 请求顺序执行，单任务请求并发度为 1。', 'tiny soft')
            label('前缀抽样随机选择文件并读取前部记录，可能受文件内部排序影响；Bottom-K 分布更均匀，'
                  '但需要遍历全部记录。', 'tiny soft')
            scope = ui.radio({'all': f'全部符合条件的叶子数据集（父级自动汇总，{len(candidates):,}）',
                              'selected': '指定数据集'}, value='selected').props('inline')
            skip = ui.checkbox('跳过已有且未过期的内容画像', value=True)
            with ui.row().classes('items-center gap-4 flex-wrap'):
                skip_blacklist = ui.checkbox('跳过黑名单', value=True)
                auto_blacklist = ui.checkbox('多次失败自动加入黑名单', value=False)
                view_blacklist = ui.button('查看目前黑名单', icon='visibility').props('flat no-caps')
            label('开启自动加入后，同一数据集连续失败 3 次进入内容识别黑名单；成功识别会清除失败记录。',
                  'tiny soft')
            with ui.dialog() as blacklist_dialog, ui.card().classes('w-[min(850px,95vw)]'):
                label('内容识别黑名单', 'section-title')
                blacklist_holder = ui.column().classes('w-full gap-2')
                with ui.row().classes('items-center gap-2'):
                    blacklist_previous = ui.button('上一页').props('flat dense no-caps')
                    blacklist_page_label = label('', 'tiny soft')
                    blacklist_next = ui.button('下一页').props('flat dense no-caps')
                ui.button('关闭', on_click=blacklist_dialog.close).props('flat no-caps')

            blacklist_page = {'value': 1}

            async def show_blacklist(page: int = 1) -> None:
                blacklist_dialog.open()
                blacklist_holder.clear()
                with blacklist_holder:
                    label('正在读取…', 'tiny soft')
                try:
                    report = await asyncio.to_thread(service.content_blacklist_page, uid,
                                                     page=page, page_size=20)
                    if page_client.is_deleted:
                        return
                    blacklist_page['value'] = report['page']
                    blacklist_page_label.set_text(f"{report['page']} / {report['page_count']}")
                    blacklist_previous.set_enabled(report['page'] > 1)
                    blacklist_next.set_enabled(report['page'] < report['page_count'])
                    blacklist_holder.clear()
                    with blacklist_holder:
                        label(f"共 {report['total']} 个数据集。", 'tiny soft')
                        for item in report['rows']:
                            with ui.column().classes('w-full border-b py-2 gap-0'):
                                label(f"{item['name_zh'] or item['name']} · 失败 {item['failure_count']} 次",
                                      'text-sm font-medium')
                                label(item['path'], 'tiny soft mono path-clip')
                                label(item['last_error'], 'tiny text-red-700')
                except Exception as exc:
                    ui.notify(str(exc), type='negative')

            view_blacklist.on_click(lambda: show_blacklist(1))
            blacklist_previous.on_click(lambda: show_blacklist(blacklist_page['value'] - 1))
            blacklist_next.on_click(lambda: show_blacklist(blacklist_page['value'] + 1))
            with ui.column().classes('w-full gap-2') as selected_area:
                with ui.row().classes('w-full items-center gap-2'):
                    search = ui.input('按名称或路径搜索').props('outlined dense clearable').classes('flex-1 min-w-56')
                    search_button = ui.button('搜索', icon='search').props('outline dense no-caps')
                selected = ui.select(quality_dataset_options(candidates[:100]), value=[], multiple=True,
                                     label='选择数据集').props(
                                         'outlined dense use-chips clearable use-input').classes('w-full')
                label('可选择上级数据集，自动展开到符合条件的叶子；每次显示最多 100 个搜索结果。', 'tiny soft')

            async def search_datasets() -> None:
                pattern = f"%{(search.value or '').strip()}%"
                selected_ids = [int(value) for value in selected.value or []]

                def fetch_options():
                    rows = [dict(row) for row in service.db.all('''SELECT id,name,name_zh,path,level
                        FROM datasets WHERE user_id=? AND status='active'
                        AND (name LIKE ? OR name_zh LIKE ? OR path LIKE ?)
                        ORDER BY level,name LIMIT 100''', (uid, pattern, pattern, pattern))]
                    known = {row['id'] for row in rows}
                    for item_id in selected_ids:
                        if item_id not in known:
                            row = service.db.one('''SELECT id,name,name_zh,path,level FROM datasets
                                WHERE user_id=? AND id=? AND status='active' ''', (uid, item_id))
                            if row:
                                rows.append(dict(row))
                    return quality_dataset_options(rows)

                options = await asyncio.to_thread(fetch_options)
                if page_client.is_deleted:
                    return
                selected.options = options
                selected.update()
                selected.run_method('showPopup')

            search_button.on_click(search_datasets)
            search.on('keydown.enter', lambda _: search_datasets())
            scope.on_value_change(lambda _: selected_area.set_visibility(scope.value == 'selected'))

            page = {'index': 1, 'size': 20}

            control_busy = False

            async def start() -> None:
                nonlocal control_busy
                if control_busy:
                    return
                try:
                    targets = [int(value) for value in selected.value or []] if scope.value == 'selected' else None
                    if scope.value == 'selected' and not targets:
                        raise ValueError('请先选择数据集')
                    if not group.value:
                        raise ValueError('请选择 Endpoint Group')
                    control_busy = True
                    for button in control_buttons:
                        button.disable()
                    report = await asyncio.to_thread(service.enqueue_content_recognition,
                        uid, int(group.value), targets, sampling_method=method.value,
                        sample_limit=int(sample_limit.value),
                        task_concurrency=int(task_concurrency.value),
                        skip_recognized=bool(skip.value),
                        skip_blacklist=bool(skip_blacklist.value),
                        auto_blacklist=bool(auto_blacklist.value),
                        management_access=has_management_access())
                    await asyncio.to_thread(service.dispatch_content_jobs)
                    if page_client.is_deleted:
                        return
                    ui.notify(f"已加入 {report['queued']} 个任务；跳过已识别 {report['skipped_recognized']} 个、"
                              f"黑名单 {report['skipped_blacklist']} 个、执行中 {report['skipped_active']} 个",
                              type='positive')
                except Exception as exc:
                    if not page_client.is_deleted:
                        ui.notify(str(exc), type='negative', timeout=7000)
                finally:
                    control_busy = False
                    if not page_client.is_deleted:
                        await render_progress(force=True)

            async def pause() -> None:
                await task_action(service.pause_content_recognition, '已请求暂停')

            async def resume() -> None:
                await task_action(service.resume_content_recognition, '已恢复', dispatch=True)

            async def terminate() -> None:
                await task_action(service.terminate_content_recognition, '已请求终止')

            async def task_action(operation, message: str, *, dispatch: bool = False) -> None:
                nonlocal control_busy
                if control_busy:
                    return
                control_busy = True
                for button in control_buttons:
                    button.disable()
                try:
                    count = await asyncio.to_thread(operation, uid)
                    if dispatch:
                        await asyncio.to_thread(service.dispatch_content_jobs)
                    if not page_client.is_deleted:
                        ui.notify(f'{message} {count} 个任务')
                except Exception as exc:
                    if not page_client.is_deleted:
                        ui.notify(str(exc), type='negative', timeout=7000)
                finally:
                    control_busy = False
                    if not page_client.is_deleted:
                        await render_progress(force=True)

            with ui.row().classes('w-full items-center gap-2 flex-wrap'):
                start_button = ui.button('开始识别', icon='play_arrow', on_click=start).props('color=primary no-caps')
                pause_button = ui.button('暂停任务', icon='pause', on_click=pause).props('outline no-caps')
                resume_button = ui.button('继续运行', icon='play_arrow', on_click=resume).props('outline no-caps')
                terminate_button = ui.button('终止任务', icon='stop', on_click=terminate).props(
                    'outline no-caps color=negative')
                control_buttons = (start_button, pause_button, resume_button, terminate_button)
            ui.separator().classes('my-2')
            batch_progress_section(service, uid, 'content')
            with ui.expansion('任务明细', icon='pending_actions', value=False).classes(
                    'w-full border border-slate-200 rounded-lg') as progress_expansion:
                label('展开后按页加载任务明细；收起时只读取状态汇总。', 'tiny soft px-2 pt-1')
                with ui.row().classes('items-center gap-3 flex-wrap px-2'):
                    label('状态筛选（不勾选＝全部）', 'tiny soft')
                    status_filters = {
                        status: ui.checkbox(f'{name}（{status}）', value=False).props('dense')
                        for status, name in (
                            ('pending', '等待'), ('running', '运行中'), ('paused', '已暂停'),
                            ('done', '已完成'), ('failed', '失败'), ('terminated', '已终止'))
                    }
                progress_holder = ui.column().classes('w-full gap-3 px-2 pb-2')

            last_progress = {'fingerprint': None}
            last_controls = {'value': None}
            progress_request = {'number': 0, 'loading': False}

            async def change_page(index: int) -> None:
                page['index'] = max(1, index)
                await render_progress(force=True)

            async def change_page_size(event) -> None:
                page['size'] = int(event.value)
                page['index'] = 1
                await render_progress(force=True)

            async def change_status_filter() -> None:
                page['index'] = 1
                await render_progress(force=True)

            async def render_progress(*, force: bool = False) -> None:
                if not force and progress_request['loading']:
                    return
                progress_request['number'] += 1
                request_number = progress_request['number']
                expanded = bool(progress_expansion.value)
                if not force:
                    progress_request['loading'] = True
                try:
                    report = await asyncio.to_thread(
                        service.content_job_progress, uid, page=page['index'],
                        page_size=page['size'], include_jobs=expanded,
                        statuses=[status for status, checkbox in status_filters.items()
                                  if checkbox.value])
                finally:
                    if not force:
                        progress_request['loading'] = False
                if page_client.is_deleted or request_number != progress_request['number']:
                    return
                page['index'] = report['page']
                counts = report['counts']
                pending = counts.get('pending', 0)
                running = counts.get('running', 0)
                paused = counts.get('paused', 0)
                actionable_running = max(0, running - report['pause_requested']
                                         - report['terminate_requested'])
                controls = (
                    bool(group_options and candidates and not (pending + running + paused)),
                    bool(pending + actionable_running), bool(paused),
                    bool(pending + paused + running - report['terminate_requested']),
                ) if not control_busy else (False, False, False, False)
                if force or controls != last_controls['value']:
                    for button, enabled in zip(control_buttons, controls):
                        button.set_enabled(enabled)
                    last_controls['value'] = controls
                if not expanded:
                    return
                fingerprint = (report['total'], report['filtered_total'],
                               report['page'], report['page_size'],
                               tuple(status for status, checkbox in status_filters.items()
                                     if checkbox.value),
                               tuple(sorted(counts.items())), report['pause_requested'],
                               report['terminate_requested'],
                               tuple((job['id'], job['status'], job['stage'],
                                      job['scanned_records'], job['sampled_records'],
                                      job['error']) for job in report['jobs']))
                if not force and fingerprint == last_progress['fingerprint']:
                    return
                last_progress['fingerprint'] = fingerprint
                progress_holder.clear()
                with progress_holder:
                    if not report['total']:
                        label('暂无内容识别任务。', 'soft')
                        return
                    finished = sum(counts.get(status, 0) for status in ('done', 'failed', 'terminated'))
                    label(f"{finished:,}/{report['total']:,} 个任务已结束 · "
                          f"等待 {counts.get('pending', 0):,} · 执行中 {counts.get('running', 0):,} · "
                          f"等待暂停 {report['pause_requested']:,} · 等待终止 {report['terminate_requested']:,} · "
                          f"成功 {counts.get('done', 0):,} · 失败 {counts.get('failed', 0):,} · "
                          f"暂停 {counts.get('paused', 0):,} · 终止 {counts.get('terminated', 0):,}",
                          'text-sm font-semibold')
                    ui.linear_progress(value=finished / max(1, report['total'])).props(
                        'rounded color=primary')
                    if not report['filtered_total']:
                        label('当前状态筛选下没有任务。', 'soft')
                        return
                    with ui.row().classes('w-full items-center justify-between gap-2 flex-wrap'):
                        label(f"任务明细 · 第 {report['page']:,}/{report['page_count']:,} 页 · "
                              f"筛选后 {report['filtered_total']:,} 条（总计 {report['total']:,} 条）", 'tiny soft')
                        with ui.row().classes('items-center gap-1'):
                            size = ui.select({20: '20 条/页', 50: '50 条/页', 100: '100 条/页'},
                                             value=report['page_size']).props(
                                                 'outlined dense options-dense').classes('w-28')
                            size.on_value_change(change_page_size)
                            previous = ui.button('上一页', icon='chevron_left',
                                on_click=lambda: change_page(report['page'] - 1)).props('flat dense no-caps')
                            next_button = ui.button('下一页', icon='chevron_right',
                                on_click=lambda: change_page(report['page'] + 1)).props(
                                    'flat dense no-caps icon-right')
                            previous.set_enabled(report['page'] > 1)
                            next_button.set_enabled(report['page'] < report['page_count'])
                    for job in report['jobs']:
                        with ui.column().classes('w-full gap-1 border-t border-slate-100 pt-3'):
                            with ui.row().classes('w-full items-center justify-between gap-2'):
                                label(job['name_zh'] or job['name'], 'text-sm font-medium')
                                label(job['status'], 'pill')
                            label(job['path'], 'tiny soft mono path-clip')
                            label(f"{job['stage']} · "
                                  f"{'Bottom-K 哈希抽样' if job['sampling_method'] == 'bottom_k' else '随机文件前缀抽样'}"
                                  f" · 目标 {job['sample_limit']:,} 条 · 任务并发 {job['task_concurrency']}", 'tiny soft')
                            if job['status'] == 'done':
                                ui.linear_progress(value=1).props('rounded size=7px color=positive')
                            elif job['status'] == 'running' and job['stage'] != '读取结构化样本':
                                ui.linear_progress().props('indeterminate rounded size=7px')
                            elif job['sampled_records']:
                                ui.linear_progress(value=min(1, job['sampled_records'] /
                                                             max(1, job['sample_limit']))).props(
                                                                 'rounded size=7px')
                            source_label = '已扫描' if job['sampling_method'] == 'bottom_k' else '估计来源'
                            label(f"{source_label} {job['scanned_records']:,} · "
                                  f"已抽样 {job['sampled_records']:,}", 'tiny soft')
                            if job['error']:
                                label(job['error'], 'tiny text-red-700')
                            ui.button('查看内容/样本', icon='open_in_new',
                                      on_click=lambda i=job['dataset_id']: ui.navigate.to(
                                          f'/details/{i}', new_tab=True)).props('flat dense no-caps')

            async def toggle_progress(event) -> None:
                if event.value:
                    await render_progress(force=True)
                else:
                    progress_holder.clear()
                    last_progress['fingerprint'] = None

            for checkbox in status_filters.values():
                checkbox.on_value_change(lambda _: change_status_filter())
            progress_expansion.on_value_change(toggle_progress)
            ui.timer(0.05, render_progress, once=True)
            ui.timer(3, render_progress)

        label('文档内容探查', 'text-xl font-semibold mt-9')
        label('文档级内容识别将在后续阶段接入。', 'tiny soft')
