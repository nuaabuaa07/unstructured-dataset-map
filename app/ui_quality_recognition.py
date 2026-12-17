"""Quality recognition task configuration and progress page."""

from __future__ import annotations

import asyncio

from nicegui import ui

from .quality_recognition import (QUALITY_CANDIDATE_LIMIT, quality_dataset_options,
                                  quality_target_summary)
from .services import PlatformService
from .ui_common import has_management_access, label, shell
from .task_progress import batch_progress_section


def quality_recognition_page(service: PlatformService) -> None:
    user, main = shell(
        service,
        '/quality-recognition',
        '质量识别',
        '选择质量识别模型、Endpoint Group 和目标数据集，查看抽样与标注进度。',
    )
    if not user:
        return
    uid = user['id']
    page_client = ui.context.client
    saved_config = service.propella_recognition_config(uid)
    groups = service.endpoint_groups(uid)
    group_options = {item['id']: item['name'] for item in groups}
    saved_group_id = saved_config.get('group_id')
    initial_group_id = (saved_group_id if saved_group_id in group_options
                        else next(iter(group_options), None))
    eligible_count = len(service.quality_eligible_datasets(uid))

    def find_datasets(needle: str = '', selected_ids: list[int] | None = None) -> dict[int, str]:
        pattern = f"%{needle.strip()}%"
        rows = [dict(row) for row in service.db.all('''SELECT id,name,name_zh,path,level
            FROM datasets
            WHERE user_id=? AND status='active'
              AND (name LIKE ? OR name_zh LIKE ? OR path LIKE ?)
            ORDER BY level,name,path LIMIT ?''',
            (uid, pattern, pattern, pattern, QUALITY_CANDIDATE_LIMIT))]
        known = {int(row['id']) for row in rows}
        selected = [int(dataset_id) for dataset_id in selected_ids or [] if int(dataset_id) not in known]
        if selected:
            placeholders = ','.join('?' for _ in selected)
            rows.extend(dict(row) for row in service.db.all(
                f'''SELECT id,name,name_zh,path,level FROM datasets
                    WHERE user_id=? AND status='active' AND id IN ({placeholders})''',
                (uid, *selected)))
        return quality_dataset_options(rows)

    with main:
        label('LLM识别质量', 'text-xl font-semibold mt-7')
        label('使用 LLM 对质量与价值、安全、受众和内容类型等维度进行结构化标注。',
              'tiny soft mt-1')
        with ui.column().classes('surface w-full p-5 mt-4 gap-4'):
            with ui.row().classes('w-full items-center gap-3 flex-wrap'):
                group_select = ui.select(
                    group_options,
                    value=initial_group_id,
                    label='vLLM Endpoint Group',
                ).props('outlined dense clearable').classes('w-80 max-w-full')
                concurrency_limit = service.available_llm_concurrency(uid, group_select.value)
                saved_concurrency = saved_config.get('concurrency')
                initial_concurrency = (saved_concurrency if isinstance(saved_concurrency, int)
                                       and 1 <= saved_concurrency <= concurrency_limit
                                       else concurrency_limit)
                concurrency_input = ui.number(
                    'Endpoint 请求并发度', value=initial_concurrency, min=1, max=concurrency_limit,
                    step=1, precision=0,
                ).props('outlined dense').classes('w-44')
                ui.button(
                    '配置 Group', icon='settings',
                    on_click=lambda: ui.navigate.to('/configuration', new_tab=True),
                ).props('flat dense no-caps')
            concurrency_hint = label(
                f'当前 Group 最多并发 {concurrency_limit} 个请求（受地址数量和服务器上限限制）；'
                '默认按 Endpoint 数量设置，超过服务器上限时取上限；已入队任务使用提交时的设置。',
                'tiny soft')

            async def update_concurrency_limit() -> None:
                group_id = group_select.value
                available = await asyncio.to_thread(service.available_llm_concurrency, uid, group_id)
                if page_client.is_deleted or group_select.value != group_id:
                    return
                concurrency_input.max = available
                concurrency_input.value = available
                concurrency_hint.set_text(
                    f'当前 Group 最多并发 {available} 个请求（受地址数量和服务器上限限制）；'
                    '默认按 Endpoint 数量设置，超过服务器上限时取上限；已入队任务使用提交时的设置。')

            group_select.on_value_change(lambda _: update_concurrency_limit())
            if not group_options:
                label('当前账号还没有可用的 Endpoint Group，请先完成配置。',
                      'tiny text-amber-700')

            with ui.column().classes('w-full gap-2'):
                label('抽样配置', 'text-sm font-semibold')
                with ui.row().classes('w-full items-center gap-3 flex-wrap'):
                    sample_limit_input = ui.number(
                        '每个数据集抽样条数',
                        value=saved_config.get('sample_limit', 100_000), min=1,
                        step=1, precision=0,
                    ).props('outlined dense').classes('w-48')
                    sampling_method_select = ui.select({
                        'file_prefix': '随机文件前缀抽样（当前策略）',
                        'bottom_k': '全量扫描 Bottom-K 哈希抽样（旧策略）',
                    }, value=(saved_config.get('sampling_method')
                              if saved_config.get('sampling_method') in {'file_prefix', 'bottom_k'}
                              else 'file_prefix'), label='抽样方法').props(
                        'outlined dense').classes('w-80 max-w-full')
                label('随机文件前缀抽样：随机选文件，顺序取每个文件前 10%；样本不足时放宽比例。'
                      '速度较快，但同一文件内不是均匀随机。', 'tiny soft')
                label('Bottom-K 哈希抽样：扫描全部记录，按记录位置哈希选出全局样本。'
                      '分布更均匀，但大数据集耗时和 I/O 更高。', 'tiny soft')

            with ui.column().classes('w-full gap-2'):
                label('识别范围', 'text-sm font-semibold')
                scope = ui.radio(
                    {'all': '全部叶子数据集（父级自动汇总）', 'selected': '指定数据集'},
                    value='all',
                ).props('inline')
                skip_recognized = ui.checkbox('跳过已完成 LLM识别质量的数据集',
                                              value=saved_config.get('skip_recognized', True))
                label('按已保存的有效直接识别结果判断；取消勾选可重新识别。', 'tiny soft')
                with ui.row().classes('items-center gap-4 flex-wrap'):
                    skip_blacklist = ui.checkbox('跳过黑名单',
                                                  value=saved_config.get('skip_blacklist', True))
                    auto_blacklist = ui.checkbox('多次失败自动加入黑名单',
                                                  value=saved_config.get('auto_blacklist', False))
                label('同一数据集连续 3 次质量识别任务失败后加入黑名单；成功识别后自动移出。', 'tiny soft')
                with ui.dialog() as blacklist_dialog, ui.card().classes('w-[min(800px,92vw)]'):
                    label('质量识别黑名单', 'section-title')
                    blacklist_items = ui.column().classes('w-full max-h-[60vh] overflow-auto gap-2')
                    ui.button('关闭', on_click=blacklist_dialog.close).props('flat no-caps')

                async def show_blacklist() -> None:
                    preview = await asyncio.to_thread(service.quality_blacklist_preview, uid)
                    blacklist_items.clear()
                    with blacklist_items:
                        label(f"共 {preview['total']:,} 个数据集；最多展示最近 100 个", 'tiny soft')
                        for item in preview['items']:
                            with ui.column().classes('w-full border-b border-slate-100 pb-2 gap-0'):
                                label(f"{item['name']} · 连续失败 {item['failure_count']} 次", 'text-sm')
                                label(item['path'], 'tiny soft mono break-all')
                                label(f"加入时间 {item['created_at']}", 'tiny soft')
                        if not preview['items']:
                            label('黑名单为空', 'soft')
                    blacklist_dialog.open()

                ui.button('预览黑名单', icon='visibility', on_click=show_blacklist).props(
                    'flat dense no-caps')

            selected_area = ui.column().classes('w-full gap-2')
            with selected_area:
                with ui.row().classes('w-full items-center gap-2'):
                    search_input = ui.input(
                        '搜索数据集名称、中文名或路径',
                    ).props('outlined dense clearable').classes('flex-1 min-w-64')
                    search_button = ui.button('搜索', icon='search').props('outline dense no-caps')
                dataset_select = ui.select(
                    find_datasets(), value=[], label='选择一个或多个数据集', multiple=True,
                ).props('outlined dense use-chips options-dense clearable use-input input-debounce=0').classes(
                    'w-full')
                label(f'每次最多展示 {QUALITY_CANDIDATE_LIMIT} 个搜索结果；已选项会始终保留。',
                      'tiny soft')

            summary = label('', 'text-sm text-blue-800')

            def selected_ids() -> list[int]:
                return [int(value) for value in (dataset_select.value or [])]

            def refresh_state() -> None:
                specified = scope.value == 'selected'
                selected_area.set_visibility(specified)
                base = quality_target_summary(scope.value, eligible_count, selected_ids())
                if specified:
                    base += ' 上级数据集会自动展开到符合条件的叶子数据集。'
                summary.set_text(base)

            async def search_datasets() -> None:
                options = await asyncio.to_thread(find_datasets, search_input.value or '', selected_ids())
                if page_client.is_deleted:
                    return
                dataset_select.options = options
                dataset_select.update()
                dataset_select.run_method('showPopup')

            search_button.on_click(search_datasets)
            search_input.on('keydown.enter', lambda _: search_datasets())
            scope.on_value_change(lambda _: refresh_state())
            dataset_select.on_value_change(lambda _: refresh_state())
            refresh_state()

            async def save_quality_config() -> None:
                try:
                    if not group_select.value:
                        raise ValueError('请选择质量识别对应的 vLLM Endpoint Group')
                    await asyncio.to_thread(service.save_propella_recognition_config,
                        uid, group_id=int(group_select.value),
                        concurrency=concurrency_input.value,
                        sample_limit=sample_limit_input.value,
                        sampling_method=sampling_method_select.value,
                        skip_recognized=bool(skip_recognized.value),
                        skip_blacklist=bool(skip_blacklist.value),
                        auto_blacklist=bool(auto_blacklist.value))
                    ui.notify('LLM识别质量默认配置已保存；识别范围和已选数据集不保存，也不会自动提交任务',
                              type='positive')
                except Exception as exc:
                    ui.notify(str(exc), type='negative', timeout=7000)

            quality_submitting = False

            async def start_quality() -> None:
                nonlocal quality_submitting
                if quality_submitting:
                    return
                try:
                    if not group_select.value:
                        raise ValueError('请选择质量识别对应的 vLLM Endpoint Group')
                    targets = selected_ids() if scope.value == 'selected' else None
                    quality_submitting = True
                    run_button.disable()
                    report = await asyncio.to_thread(service.enqueue_propella_quality,
                        uid, int(group_select.value), targets,
                        sample_limit=sample_limit_input.value,
                        sampling_method=sampling_method_select.value,
                        concurrency=concurrency_input.value,
                        skip_recognized=skip_recognized.value,
                        skip_blacklist=skip_blacklist.value,
                        auto_blacklist=auto_blacklist.value,
                        management_access=has_management_access())
                    if page_client.is_deleted:
                        return
                    ui.notify(f"已加入 {report['queued']:,} 个叶子数据集任务；"
                              f"跳过已识别 {report['skipped_recognized']:,} 个"
                              f"、黑名单 {report['skipped_blacklist']:,} 个"
                              f"、执行中 {report['skipped_active']:,} 个")
                except Exception as exc:
                    if not page_client.is_deleted:
                        ui.notify(str(exc), type='negative', timeout=7000)
                finally:
                    quality_submitting = False
                    if not page_client.is_deleted:
                        await render_progress(force=True)

            async def resume_quality() -> None:
                count = await asyncio.to_thread(service.resume_quality, uid)
                await render_progress()
                ui.notify(f'已恢复 {count} 个 LLM识别质量任务；后台将继续执行', type='positive')

            async def pause_quality() -> None:
                report = await asyncio.to_thread(service.pause_quality, uid)
                await render_progress()
                ui.notify(f"已暂停 {report['queued_paused']} 个等待任务；"
                          f"{report['running_pause_requested']} 个执行中任务将在当前请求结束后暂停",
                          type='warning')

            async def import_quality(event) -> None:
                try:
                    raw = await event.file.read()
                    report = await asyncio.to_thread(service.import_quality_results, uid, raw,
                                                     management_access=has_management_access())
                    ui.notify(f"已导入 {report['imported']} 项 LLM识别质量结果；"
                              f"跳过 {len(report['skipped'])} 项")
                    await render_progress()
                except Exception as exc:
                    ui.notify(str(exc), type='negative', timeout=7000)

            with ui.dialog() as terminate_dialog, ui.card().classes('w-[min(540px,90vw)] gap-3'):
                label('终止 LLM识别质量任务？', 'section-title')
                label('等待中和暂停中的任务将立即终止；正在调用模型的任务会在当前请求结束后终止。已完成并保存的识别结果不受影响。',
                      'soft text-sm')

                async def confirm_terminate() -> None:
                    report = await asyncio.to_thread(service.terminate_quality, uid)
                    terminate_dialog.close()
                    await render_progress()
                    ui.notify(f"已终止 {report['queued_terminated']} 个等待／暂停任务，"
                              f"已清理 {report['orphaned_terminated']} 个残留运行状态；"
                              f"{report['running_stop_requested']} 个执行中任务已请求终止",
                              type='warning')

                with ui.row().classes('w-full justify-end'):
                    ui.button('返回', on_click=terminate_dialog.close).props('flat')
                    ui.button('确认终止', on_click=confirm_terminate).props('color=negative')

            with ui.row().classes('w-full items-center gap-3 flex-wrap pt-1'):
                ui.button('保存配置', icon='save', on_click=save_quality_config).props(
                    'outline no-caps color=primary')
                run_button = ui.button('开始识别', icon='play_arrow',
                                       on_click=start_quality).props('color=primary no-caps')
                resume_button = ui.button('继续运行', icon='play_arrow',
                                          on_click=resume_quality).props('outline no-caps color=primary')
                pause_button = ui.button('暂停任务', icon='pause_circle',
                                         on_click=pause_quality).props('outline no-caps')
                terminate_button = ui.button('终止任务', icon='stop_circle',
                                             on_click=terminate_dialog.open).props(
                                                 'outline no-caps color=negative')
                ui.button('导出结果', icon='download', on_click=lambda: ui.download.content(
                    service.export_quality_results(uid), 'llm-quality-results.zip',
                    'application/zip')).props('outline no-caps')
                ui.button('导入结果', icon='upload_file',
                          on_click=lambda: quality_uploader.run_method('pickFiles')).props(
                              'outline no-caps')
                with ui.element('div').classes('hidden'):
                    quality_uploader = ui.upload(on_upload=import_quality, auto_upload=True,
                                                 max_file_size=500_000_000).props('accept=.zip')
                label('抽样配置随任务保存；“继续运行”沿用该任务原有的抽样方法和条数。', 'tiny soft')
            ui.separator().classes('my-2')
            batch_progress_section(service, uid, 'quality')
            progress_page = {'index': 1, 'size': 20}
            with ui.expansion('当前批次任务明细', icon='pending_actions', value=False).classes(
                    'w-full border border-slate-200 rounded-lg') as progress_expansion:
                label('展开后仅加载当前页任务；收起时不加载任务明细。', 'tiny soft px-2 pt-1')
                with ui.row().classes('items-center gap-3 flex-wrap px-2'):
                    label('状态筛选（不勾选＝全部）', 'tiny soft')
                    status_filters = {
                        status: ui.checkbox(f'{name}（{status}）', value=False).props('dense')
                        for status, name in (
                            ('pending', '等待'), ('running', '运行中'), ('paused', '已暂停'),
                            ('done', '已完成'), ('failed', '失败'), ('terminated', '已终止'))
                    }
                progress_holder = ui.column().classes('w-full gap-3 px-2 pb-2')

        progress_render_fingerprint = {'value': None}
        progress_control_state = {'value': None}
        progress_request = {'number': 0, 'loading': False}

        async def change_progress_page(index: int) -> None:
            progress_page['index'] = max(1, index)
            await render_progress(force=True)

        async def change_progress_page_size(event) -> None:
            progress_page['size'] = int(event.value)
            progress_page['index'] = 1
            await render_progress(force=True)

        async def change_status_filter() -> None:
            progress_page['index'] = 1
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
                progress = await asyncio.to_thread(
                    service.quality_progress, uid, page=progress_page['index'],
                    page_size=progress_page['size'], include_jobs=expanded,
                    statuses=[status for status, checkbox in status_filters.items()
                              if checkbox.value])
            finally:
                if not force:
                    progress_request['loading'] = False
            if page_client.is_deleted or request_number != progress_request['number']:
                return
            progress_page['index'] = progress['page']

            active = progress['pending'] + progress['running']
            unfinished = active + progress['paused']
            controls = (
                bool(group_options and eligible_count and not unfinished and not quality_submitting),
                bool(progress['resumable']), bool(active), bool(unfinished),
            )
            # Submission disables this button directly, even if progress never changes.
            run_button.set_enabled(controls[0])
            if controls != progress_control_state['value']:
                resume_button.set_enabled(controls[1])
                pause_button.set_enabled(controls[2])
                terminate_button.set_enabled(controls[3])
                progress_control_state['value'] = controls
            if not expanded:
                return

            fingerprint = (
                progress.get('batch_id'), progress['total'], progress['done'], progress['failed'],
                progress['pending'], progress['running'], progress['paused'], progress['terminated'],
                progress['page'], progress['page_size'], progress['page_count'],
                progress['filtered_total'], tuple(status for status, checkbox in status_filters.items()
                                                  if checkbox.value),
                tuple((job['id'], job['status'], job['stage'], job['scanned_records'],
                       job['sampled_records'], job['annotated_records'], job['failed_records'],
                       job['llm_concurrency'], job.get('error')) for job in progress['jobs']),
            )
            if not force and fingerprint == progress_render_fingerprint['value']:
                return
            progress_render_fingerprint['value'] = fingerprint
            progress_holder.clear()
            with progress_holder:
                if not progress['total']:
                    label('暂无 LLM识别质量任务。', 'soft')
                    return
                finished = progress['done'] + progress['failed'] + progress['terminated']
                label(f"批次 #{progress['batch_id']} · {finished:,}/{progress['total']:,} 个数据集完成 · "
                      f"成功 {progress['done']:,} · 失败 {progress['failed']:,} · "
                      f"暂停 {progress['paused']:,} · 终止 {progress['terminated']:,}",
                      'text-sm font-semibold')
                ui.linear_progress(value=finished / max(1, progress['total'])).props('rounded color=primary')
                if not progress['filtered_total']:
                    label('当前状态筛选下没有任务。', 'soft')
                    return
                with ui.row().classes('w-full items-center justify-between gap-2 flex-wrap'):
                    label(f"任务明细 · 第 {progress['page']:,}/{progress['page_count']:,} 页 · "
                          f"筛选后 {progress['filtered_total']:,} 条（总计 {progress['total']:,} 条）", 'tiny soft')
                    with ui.row().classes('items-center gap-1'):
                        page_size_select = ui.select(
                            {20: '20 条/页', 50: '50 条/页', 100: '100 条/页'},
                            value=progress['page_size'],
                        ).props('outlined dense options-dense').classes('w-28')
                        page_size_select.on_value_change(change_progress_page_size)
                        previous_button = ui.button(
                            '上一页', icon='chevron_left',
                            on_click=lambda: change_progress_page(progress['page'] - 1),
                        ).props('flat dense no-caps')
                        next_button = ui.button(
                            '下一页', icon='chevron_right',
                            on_click=lambda: change_progress_page(progress['page'] + 1),
                        ).props('flat dense no-caps icon-right')
                        previous_button.set_enabled(progress['page'] > 1)
                        next_button.set_enabled(progress['page'] < progress['page_count'])
                for job in progress['jobs']:
                    with ui.column().classes('w-full gap-1 border-t border-slate-100 pt-3'):
                        with ui.row().classes('w-full items-center justify-between gap-2'):
                            label(f"{job['dataset_name']} · {job['stage']} · 请求并发 "
                                  f"{job['llm_concurrency']}", 'text-sm')
                            with ui.row().classes('items-center gap-2'):
                                ui.button('查看质量', icon='open_in_new',
                                          on_click=lambda dataset_id=job['dataset_id']:
                                              ui.navigate.to(f'/details/{dataset_id}?tab=quality',
                                                             new_tab=True)).props('flat dense no-caps')
                                label(job['status'], 'pill')
                        label(job['dataset_path'], 'tiny soft mono path-clip')
                        label(f"抽样方法：{'Bottom-K 哈希抽样' if job['sampling_method'] == 'bottom_k' else '随机文件前缀抽样'}"
                              f" · 目标 {job['sample_limit']:,} 条", 'tiny soft')
                        if job['sampled_records']:
                            handled = job['annotated_records'] + job['failed_records']
                            ui.linear_progress(value=handled / max(1, job['sampled_records'])).props(
                                'rounded size=7px')
                            label(f"抽样 {job['sampled_records']:,} · 已标注 {job['annotated_records']:,} · "
                                  f"失败 {job['failed_records']:,}", 'tiny soft')
                        elif job['scanned_records']:
                            ui.linear_progress().props('indeterminate rounded size=7px')
                            label(f"已探查 {job['scanned_records']:,} 条记录，正在规划文件抽样。", 'tiny soft')
                        if job.get('error'):
                            label(job['error'].replace('Propella', 'LLM识别质量').replace(
                                'propella', 'LLM识别质量'), 'tiny text-red-700')

        async def toggle_progress_details(event) -> None:
            if event.value:
                await render_progress(force=True)
            else:
                progress_holder.clear()
                progress_render_fingerprint['value'] = None

        for checkbox in status_filters.values():
            checkbox.on_value_change(lambda _: change_status_filter())
        progress_expansion.on_value_change(toggle_progress_details)
        ui.timer(0.05, render_progress, once=True)
        ui.timer(3.0, render_progress)

        with ui.expansion('LLM识别质量输出说明', icon='schema').classes(
                'w-full surface mt-4'):
            label('模型逐条返回 18 项结构化属性；原始 JSON 压缩保存为模型资产，数据库保存统计分布。',
                  'text-sm soft')
            with ui.row().classes('w-full gap-2 flex-wrap mt-2'):
                for category in ('核心内容', '内容分类', '质量与价值', '受众与用途', '安全与合规', '地域相关性'):
                    label(category, 'pill')
