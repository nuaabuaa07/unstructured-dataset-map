"""Single-page path recognition and metadata generation workflow."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from nicegui import ui

from .services import PlatformService
from .ui_concurrency import concurrency_control
from .ui_common import has_management_access, label, shell
from .ui_manual_datasets import manual_dataset_section
from .ui_registration_workflows import registration_workflow_section
from .task_progress import batch_progress_section


def _error(exc: Exception):
    ui.notify(str(exc), type='negative', timeout=6000)


def recognition_page(service: PlatformService):
    user, main = shell(service, '/registry', '数据集识别', '先配置数据源和规则，再扫描路径或生成元数据。')
    if not user:
        return
    uid = user['id']
    page_client = ui.context.client

    def page_is_live() -> bool:
        return not page_client.is_deleted and page_client.has_socket_connection

    settings = service.settings(uid)
    group_options = {item['id']: item['name'] for item in service.endpoint_groups(uid)}

    def report_section(kind: str, title: str):
        status_labels = {'done': '完成', 'partial': '部分失败', 'error': '失败',
                         'terminated': '已终止'}
        with ui.expansion(title, icon='summarize').classes('w-full border rounded-lg') as expansion:
            label('按完成时间排列；点击记录查看根目录或任务批次详情。', 'tiny soft')
            with ui.row().classes('w-full items-center justify-end'):
                refresh_button = ui.button('刷新报告', icon='refresh').props('flat dense no-caps')
            holder = ui.column().classes('w-full gap-1')
            older_button = ui.button('加载更早报告').props('flat dense no-caps')
            older_button.set_visibility(False)
            cursor = {'id': None}

            def local_time(value: str) -> str:
                return datetime.fromisoformat(value).replace(tzinfo=timezone.utc).astimezone(
                    ZoneInfo('Asia/Shanghai')).strftime('%Y-%m-%d %H:%M:%S')

            async def show_detail(report_id: int):
                report = await asyncio.to_thread(service.report_detail, uid, kind, report_id)
                if not page_is_live():
                    return
                data = report['payload']
                started_at = report.get('started_at') or data.get('started_at')
                with ui.dialog() as dialog, ui.card().classes('w-[min(850px,94vw)] max-h-[85vh] overflow-auto gap-3'):
                    label(f'{title} #{report_id}', 'section-title')
                    label((f"开始：{local_time(started_at)} · " if started_at else '') +
                          f"完成：{local_time(report['finished_at'])} · 用户：{report['username']} · "
                          f"识别数据集：{data.get('recognized_datasets', 0):,} 个 · "
                          f"状态：{status_labels.get(data.get('status', report.get('status', '')), '未知')}",
                          'tiny soft')
                    if kind == 'scan':
                        label(f"新增注册 {data.get('new_datasets', 0):,} 个 · "
                              f"耗时 {data.get('elapsed_seconds', 0)} 秒 · "
                              f"失败根目录 {data.get('error_count', 0)} 个", 'text-sm')
                        for root in data.get('roots', []):
                            with ui.column().classes('w-full gap-0 border-b py-2'):
                                label(root.get('root', ''), 'tiny mono break-all')
                                label(f"识别 {root.get('datasets', 0):,} 个 · "
                                      f"新增 {root.get('new_datasets', 0):,} 个 · "
                                      f"遍历 {root.get('directories', 0):,} 个目录 · "
                                      f"LLM 排除 {root.get('llm_rejected', 0):,} 个 · "
                                      f"耗时 {root.get('seconds', 0)} 秒", 'tiny soft')
                                if root.get('error'):
                                    label(root['error'], 'tiny text-red-700 break-all')
                        if data.get('error'):
                            label(data['error'], 'tiny text-red-700 break-all')
                    else:
                        label(f"任务总数 {data.get('total', 0):,} · 成功 {data.get('done', 0):,} · "
                              f"失败 {data.get('failed', 0):,} · "
                              f"终止 {data.get('terminated', 0):,}", 'text-sm')
                        for failure in data.get('failures', []):
                            with ui.column().classes('w-full gap-0 border-b py-2'):
                                label(f"{failure['dataset_name']} · {failure['dataset_path']}",
                                      'tiny mono break-all')
                                label(failure.get('error') or '', 'tiny text-red-700 break-all')
                        if data.get('failed', 0) > len(data.get('failures', [])):
                            label('仅展示前 20 条失败详情；可在下方识别失败查询中查看更多。', 'tiny soft')
                    ui.button('关闭', on_click=dialog.close).props('flat no-caps')
                dialog.open()

            async def load_reports(reset: bool = False):
                page = await asyncio.to_thread(
                    service.report_list, uid, kind, before_id=None if reset else cursor['id'])
                if not page_is_live():
                    return
                if reset:
                    holder.clear()
                    cursor['id'] = None
                with holder:
                    for item in page['items']:
                        with ui.row().classes('w-full items-center gap-2 border-b py-1'):
                            ui.button(f"{local_time(item['finished_at'])} · {item['username']} · "
                                      f"识别 {item['recognized_datasets']:,} 个 · "
                                      f"{status_labels.get(item['status'], '未知')}",
                                      on_click=lambda report_id=item['id']: show_detail(report_id)).props(
                                'flat dense no-caps').classes('text-left')
                    if reset and not page['items']:
                        label('暂无已完成报告', 'tiny soft')
                if page['items']:
                    cursor['id'] = page['items'][-1]['id']
                older_button.set_visibility(page['has_more'])

            expansion.on('show', lambda _: load_reports(True))
            refresh_button.on_click(lambda: load_reports(True))
            older_button.on_click(lambda: load_reports(False))
            return lambda: load_reports(True) if expansion.value else None

    with main:
        label('路径扫描', 'text-xl font-semibold mt-7')
        label('所有 1–4 级数据集都对应实际文件夹路径。', 'tiny soft')

        scan_card = ui.column().classes('surface w-full p-5 mt-4 gap-4')
        with scan_card:
            label('数据根目录', 'section-title')
            label('可添加 YAML 未列出的绝对目录；目录必须可访问且不能包含平台存储目录。停用仅排除本根目录的路径扫描，不影响目录探索或已注册数据集。', 'tiny soft')
            roots_holder = ui.column().classes('w-full gap-2')

            def render_roots():
                roots_holder.clear()
                with roots_holder:
                    for root in service.roots(uid):
                        with ui.row().classes('w-full items-center gap-2'):
                            ui.icon('storage').classes('text-blue-600')
                            path_input = ui.input(value=root['path']).props('outlined dense').classes('mono flex-1')

                            def save_root(r=root, control=path_input):
                                try:
                                    service.update_root(uid, r['id'], control.value or '')
                                    ui.notify('根目录已更新；请重新扫描')
                                    render_roots()
                                except Exception as exc:
                                    _error(exc)

                            ui.button(icon='save', on_click=save_root).props('flat round dense').tooltip('保存路径')
                            label('可用' if Path(root['path']).is_dir() else '不存在',
                                  'pill' if Path(root['path']).is_dir() else 'pill warn-pill')
                            enabled = ui.switch('启用', value=bool(root['enabled'])).tooltip(
                                '仅控制路径扫描是否包含该根目录；目录探索仍可查看。')

                            def set_enabled(r=root, control=enabled):
                                try:
                                    service.set_root_enabled(uid, r['id'], bool(control.value))
                                    ui.notify('根目录状态已保存')
                                except Exception as exc:
                                    _error(exc)

                            enabled.on_value_change(lambda _, callback=set_enabled: callback())
                        if root['last_scan_error']:
                            label(root['last_scan_error'], 'tiny text-red-600')

            render_roots()
            with ui.row().classes('w-full items-end gap-2'):
                root_input = ui.input('新增根目录绝对路径').props('outlined dense').classes('flex-1')

                def add_root():
                    try:
                        service.add_root(uid, root_input.value or '')
                        root_input.value = ''
                        render_roots()
                        ui.notify('根目录已添加')
                    except Exception as exc:
                        _error(exc)

                ui.button('添加', icon='add', on_click=add_root).props('outline no-caps')

        rule_holders = {}

        def render_rules():
            rules = service.rules(uid)
            for kind, holder in rule_holders.items():
                holder.clear()
                with holder:
                    for rule in (row for row in rules if row['kind'] == kind):
                        with ui.row().classes('w-full items-center gap-2'):
                            path_input = ui.input(value=rule['path']).props('outlined dense').classes('flex-1 mono')

                            def save_rule(r=rule, control=path_input):
                                try:
                                    service.update_rule(uid, r['id'], control.value or '')
                                    ui.notify('规则已更新；重新扫描后生效')
                                except Exception as exc:
                                    _error(exc)

                            def remove_rule(r=rule):
                                try:
                                    service.remove_rule(uid, r['id'])
                                    ui.notify('规则已移除')
                                    render_rules()
                                except Exception as exc:
                                    _error(exc)

                            ui.button(icon='save', on_click=save_rule).props('flat round dense').tooltip('保存修改')
                            ui.button(icon='close', on_click=remove_rule).props('flat round dense').tooltip('移除规则')
                    if not any(row['kind'] == kind for row in rules):
                        label('列表为空', 'tiny soft')

        with scan_card, ui.element('div').classes('grid grid-cols-1 xl:grid-cols-2 gap-4 w-full'):
            for kind, title, hint in (
                ('allow', '白名单', '指定目录强制注册为数据集。'),
                ('deny', '黑名单', '跳过指定目录及其子树。'),
            ):
                with ui.column().classes('w-full p-4 gap-3 border border-slate-200 rounded-xl'):
                    label(title, 'section-title')
                    label(hint, 'tiny soft')
                    rule_holders[kind] = ui.column().classes('w-full gap-2')
                    with ui.row().classes('w-full items-end gap-2'):
                        entry = ui.input('目录绝对路径').props('outlined dense').classes('flex-1')

                        def add_rule(rule_kind=kind, control=entry):
                            try:
                                service.add_rule(uid, control.value or '', rule_kind)
                                control.value = ''
                                render_rules()
                                ui.notify('规则已添加；重新扫描后生效')
                            except Exception as exc:
                                _error(exc)

                        ui.button('添加', icon='add', on_click=add_rule).props('outline no-caps')
                    if kind == 'allow':
                        def save_whitelist_snapshot():
                            with ui.dialog() as dialog, ui.card().classes('w-[min(560px,94vw)] gap-3'):
                                label('保存当前白名单快照', 'section-title')
                                snapshot_name = ui.input('快照名称', value=datetime.now(
                                    ZoneInfo('Asia/Shanghai')).strftime('白名单 %Y-%m-%d %H:%M')).props(
                                        'outlined dense').classes('w-full')
                                label('仅保存当前白名单路径；不会修改黑名单或数据集。', 'tiny soft')

                                def save_snapshot():
                                    try:
                                        service.save_whitelist_snapshot(uid, snapshot_name.value or '')
                                        dialog.close()
                                        ui.notify('白名单快照已保存')
                                    except Exception as exc:
                                        _error(exc)

                                with ui.row().classes('w-full justify-end'):
                                    ui.button('取消', on_click=dialog.close).props('flat')
                                    ui.button('保存快照', on_click=save_snapshot).props('color=primary')
                            dialog.open()

                        def browse_whitelist_snapshots():
                            def snapshot_time(value: str) -> str:
                                return datetime.fromisoformat(value).replace(tzinfo=timezone.utc).astimezone(
                                    ZoneInfo('Asia/Shanghai')).strftime('%Y-%m-%d %H:%M:%S')

                            with ui.dialog() as dialog, ui.card().classes(
                                    'w-[min(800px,95vw)] max-h-[85vh] overflow-auto gap-3'):
                                label('加载历史白名单快照', 'section-title')
                                label('选择记录可预览路径；确认后将替换当前白名单，黑名单保持不变。', 'tiny soft')
                                list_holder = ui.column().classes('w-full gap-1')
                                older = ui.button('加载更早快照').props('flat dense no-caps')
                                cursor = {'id': None}

                                def preview(snapshot_id: int):
                                    try:
                                        snapshot = service.whitelist_snapshot_detail(uid, snapshot_id)
                                    except Exception as exc:
                                        _error(exc)
                                        return
                                    with ui.dialog() as preview_dialog, ui.card().classes(
                                            'w-[min(850px,95vw)] max-h-[85vh] overflow-auto gap-3'):
                                        label(snapshot['name'], 'section-title')
                                        label(f"{snapshot_time(snapshot['created_at'])} · "
                                              f"{snapshot['path_count']} 条路径",
                                              'tiny soft')
                                        path_holder = ui.column().classes('w-full max-h-[55vh] overflow-auto gap-1')
                                        count = {'shown': 0}
                                        more = ui.button('显示更多路径').props('flat dense no-caps')

                                        def show_more():
                                            end = min(len(snapshot['paths']), count['shown'] + 100)
                                            with path_holder:
                                                for path in snapshot['paths'][count['shown']:end]:
                                                    label(path, 'tiny mono break-all')
                                            count['shown'] = end
                                            more.set_visibility(end < len(snapshot['paths']))

                                        more.on_click(show_more)
                                        show_more()

                                        def confirm_load():
                                            try:
                                                result = service.load_whitelist_snapshot(uid, snapshot_id)
                                                preview_dialog.close()
                                                dialog.close()
                                                render_rules()
                                                ui.notify(f"已加载“{result['name']}”，白名单 {result['count']} 条")
                                            except Exception as exc:
                                                _error(exc)

                                        with ui.row().classes('w-full justify-end'):
                                            ui.button('关闭', on_click=preview_dialog.close).props('flat')
                                            ui.button('确认替换当前白名单', on_click=confirm_load).props(
                                                'color=primary')
                                    preview_dialog.open()

                                def load_page():
                                    page = service.whitelist_snapshots(uid, before_id=cursor['id'])
                                    with list_holder:
                                        for item in page:
                                            ui.button(
                                                f"{snapshot_time(item['created_at'])} · "
                                                f"{item['name']} · {item['path_count']} 条",
                                                on_click=lambda sid=item['id']: preview(sid)).props(
                                                    'flat dense no-caps').classes('text-left w-full')
                                        if not page and cursor['id'] is None:
                                            label('暂无白名单快照', 'tiny soft')
                                    if page:
                                        cursor['id'] = page[-1]['id']
                                    older.set_visibility(len(page) == 30)

                                older.on_click(load_page)
                                load_page()
                                ui.button('关闭', on_click=dialog.close).props('flat')
                            dialog.open()

                        with ui.row().classes('items-center gap-2 flex-wrap'):
                            ui.button('保存当前白名单快照', icon='save',
                                      on_click=save_whitelist_snapshot).props('outline dense no-caps')
                            ui.button('加载历史快照', icon='history',
                                      on_click=browse_whitelist_snapshots).props('outline dense no-caps')
        render_rules()

        with scan_card, ui.column().classes('w-full pt-4 gap-3 border-t border-slate-200'):
            label('启动路径扫描', 'section-title')
            label('先确认上方的根目录及黑白名单，再启动识别。扫描仅读取目录项和文件元信息。', 'tiny soft')
            label(f'每个根目录的遍历时间预算：{service.config.max_scan_seconds / 3600:g} 小时；'
                  'LLM 辅助检测和命名耗时不计入该遍历预算。', 'tiny soft')
            with ui.row().classes('items-center gap-3 flex-wrap'):
                skip_existing = ui.checkbox('跳过已有数据集', value=bool(settings['scan_skip_existing']))
                with ui.row().classes('items-center gap-1'):
                    whitelist_only = ui.checkbox('仅扫描白名单', value=bool(settings['scan_whitelist_only']))
                    ui.icon('help_outline').classes('text-slate-400 text-base cursor-help').tooltip(
                        '勾选后，本次只扫描位于已启用数据根目录内的白名单路径；不符合条件的路径会提示处理。'
                        '新数据集接到最近的已注册上游数据集，按父子关系确定 L 级别，'
                        '不会把白名单目录直接当作 L1，也不会自动注册中间目录。'
                        '白名单外的已有数据集不会标记失效；已有祖先的汇总统计保留上次完整扫描值。'
                        '若上游已是 L4 且无法安全接入子集，会提示执行完整扫描。'
                    ).classes('max-w-sm whitespace-normal')
            label('跳过已有默认开启：已注册路径保持原记录；关闭后按当前目录重新覆盖扫描字段。', 'tiny soft')
            label('仅扫描白名单默认关闭；开启后只遍历白名单目录，并接到最近的已注册上游数据集。'
                  '白名单必须位于已启用的根目录内；未扫描范围的数据集不会标为失效。'
                  '既有祖先的汇总统计保留上次完整扫描值。', 'tiny soft')
            with ui.row().classes('w-full items-center gap-3 flex-wrap'):
                use_llm = ui.checkbox('使用 LLM 优化数据集名称', value=bool(settings['scan_use_llm']))
                detect_llm = ui.checkbox('LLM 辅助检测', value=bool(settings['scan_llm_detect']))
                scan_group = ui.select(group_options, value=settings['scan_llm_group_id'],
                                       label='LLM Endpoint Group').props('outlined dense clearable').classes('w-64')
                scan_concurrency = concurrency_control(
                    service, uid, scan_group, settings['scan_llm_concurrency'])
                ui.button('配置 Group', icon='settings', on_click=lambda: ui.navigate.to('/configuration', new_tab=True)).props('flat dense no-caps')
            label('辅助检测只审核新识别的自动候选；白名单不审核。只有明确且高置信度判定“不适合作为训练/评测数据”时才排除，接口失败则保留。', 'tiny soft')
            label('每个 L1 最多保留 300 个子数据集（不含 L1 本身）。超出时按 LLM 目录评分择优，需选择 Endpoint Group；'
                  '白名单目录及其必要上级目录优先保留；若必保留子集超过 300 个，该根目录扫描失败并保留旧索引。', 'tiny soft')

            async def persist_scan(options=None):
                if scan_concurrency.value is None:
                    raise ValueError('请填写路径扫描最大并发数')
                if options is None:
                    options = (bool(use_llm.value), scan_group.value,
                               bool(skip_existing.value), bool(detect_llm.value),
                               scan_concurrency.value, bool(whitelist_only.value))
                await asyncio.to_thread(
                    service.save_scan_options, uid, *options)

            async def save_scan():
                try:
                    await persist_scan()
                    ui.notify('路径扫描配置已保存')
                except Exception as exc:
                    _error(exc)

            ui.button('保存扫描配置', icon='save', on_click=save_scan).props('outline no-caps').classes('self-start')
            status = label('等待扫描', 'tiny soft')
            root_progress = ui.linear_progress(value=0).classes('w-full')
            activity_progress = ui.linear_progress().props('indeterminate').classes('w-full')
            activity_progress.set_visibility(False)
            idle_report_checked = False

            def update_scan_progress(state, latest_report=None):
                nonlocal idle_report_checked
                phase = state.get('phase', 'idle')
                active = phase in {'scanning', 'screening', 'naming'}
                busy = active or phase in {'pausing', 'terminating'}
                resumable = bool(state.get('resumable'))
                activity_progress.set_visibility(busy)
                scan_resume_button.disable() if busy or not resumable else scan_resume_button.enable()
                scan_pause_button.disable() if not active else scan_pause_button.enable()
                scan_terminate_button.disable() if not (active or phase == 'pausing' or resumable) else scan_terminate_button.enable()
                if state.get('root_count'):
                    root_progress.value = min(1, state.get('root_index', 0) / state['root_count'])
                if phase == 'scanning':
                    status.text = (f"扫描中 · 根目录 {state.get('root_index', 0) + 1}/{state.get('root_count', 0)} · "
                                   f"已遍历 {state.get('directories', 0):,} 目录 / {state.get('files', 0):,} 文件 · "
                                   f"{state.get('elapsed', 0)} 秒 · {state.get('root', '')}")
                elif phase == 'screening':
                    if state.get('screen_stage') == 'preparing':
                        status.text = (f"候选样本准备 · 已处理 {state.get('prepare_done', 0):,}/"
                                       f"{state.get('prepare_total', 0):,} 目录候选 · "
                                       f"可送检 {state.get('prepared_candidates', 0):,} · "
                                       f"{state.get('elapsed', 0)} 秒")
                    else:
                        stage_label = ('L1 子集评分' if state.get('screen_stage') == 'scoring'
                                       else 'LLM 辅助检测')
                        status.text = (f"{stage_label} · {state.get('screened', 0):,}/"
                                       f"{state.get('screen_total', 0):,} 候选 · "
                                       f"{state.get('elapsed', 0)} 秒")
                elif phase == 'naming':
                    status.text = (f"正在优化名称 · {state.get('naming_done', 0)}/{state.get('naming_total', 0)} "
                                   f"数据集 · {state.get('elapsed', 0)} 秒")
                elif phase == 'error':
                    status.text = f"扫描失败：{state.get('error', '')}"
                elif phase == 'pausing':
                    status.text = '正在暂停扫描；若正在等待 LLM 响应，会在本次请求结束后暂停…'
                elif phase == 'terminating':
                    status.text = '正在终止扫描；若正在等待 LLM 响应，会在本次请求结束后终止…'
                elif phase == 'paused':
                    status.text = '扫描已暂停；继续运行会从未完成的根目录重新开始。'
                elif phase == 'terminated':
                    status.text = '扫描已终止；断点已清除，已完成的根目录结果保留。'
                elif phase == 'interrupted':
                    status.text = '上次扫描未完成；可从未完成的根目录继续扫描。'
                elif phase == 'done':
                    failures = state.get('error_count', 0)
                    status.text = (f"路径扫描已完成 · 识别 {state.get('recognized_datasets', 0):,} 个 · "
                                   f"新增 {state.get('new_datasets', 0):,} 个 · "
                                   f"失败根目录 {failures} 个 · 耗时 {state.get('elapsed', 0)} 秒；"
                                   '详情见路径扫描报告。')
                    root_progress.value = 1
                elif phase == 'idle' and not idle_report_checked:
                    idle_report_checked = True
                    if latest_report:
                        report = latest_report
                        report_status = {'done': '完成', 'partial': '部分失败',
                                         'error': '失败', 'terminated': '已终止'}.get(
                                             report['status'], report['status'])
                        status.text = (f"上次路径扫描：{report['recognized_datasets']:,} 个数据集 · "
                                       f"{report_status}；详情见路径扫描报告。")
                scan_button.disable() if busy or resumable else scan_button.enable()

            async def refresh_scan_progress():
                state = await asyncio.to_thread(service.scan_status, uid)
                latest = None
                if state.get('phase', 'idle') == 'idle' and not idle_report_checked:
                    reports = await asyncio.to_thread(service.report_list, uid, 'scan', limit=1)
                    latest = next(iter(reports['items']), None)
                if page_is_live():
                    update_scan_progress(state, latest)

            ui.timer(10, refresh_scan_progress)
            ui.timer(0.05, refresh_scan_progress, once=True)

            async def scan_now():
                try:
                    current = await asyncio.to_thread(service.scan_status, uid)
                    if current.get('phase') in {'scanning', 'screening', 'naming', 'pausing', 'terminating'}:
                        update_scan_progress(current)
                        ui.notify('扫描正在进行，进度已显示在下方')
                        return
                    if scan_concurrency.value is None:
                        raise ValueError('请填写路径扫描最大并发数')
                    scan_options = (bool(use_llm.value), scan_group.value,
                                    bool(skip_existing.value), bool(detect_llm.value),
                                    int(scan_concurrency.value), bool(whitelist_only.value))
                    await persist_scan(scan_options)
                    status.text = '正在扫描，请稍候…'
                    result = await asyncio.to_thread(
                        service.scan, uid, *scan_options[:5], whitelist_only=scan_options[5],
                        management_access=has_management_access())
                    if not page_is_live():
                        return
                    if any(row.get('paused') or row.get('terminated') for row in result):
                        await refresh_scan_progress()
                        ui.notify('扫描已暂停' if result[-1].get('paused') else '扫描已终止', type='warning')
                        return
                    status.text = '；'.join(f"{Path(row['root']).name}: {row.get('datasets', '失败')} 个数据集 / {row.get('seconds', '-')} 秒" for row in result)
                    await refresh_scan_progress()
                    errors = [row['error'] for row in result if row.get('error')]
                    screen_failures = sum(row.get('llm_detection_failures', 0) for row in result)
                    await refresh_scan_reports()
                    message = ('扫描完成' if not errors else f'扫描结束，{len(errors)} 个根目录失败')
                    if screen_failures:
                        message += f'；{screen_failures} 批 LLM 检测失败，相关候选已保留'
                    whitelist_over = sum(limit['whitelist_over_limit']
                                         for row in result for limit in row.get('l1_limits', []))
                    if whitelist_over:
                        message += f'；{whitelist_over} 个 L1 的白名单子集达到限额'
                    ui.notify(message, type='positive' if not errors and not screen_failures else 'warning')
                except Exception as exc:
                    if page_is_live():
                        status.text = f'扫描或命名失败：{exc}'
                        _error(exc)

            async def resume_scan_now():
                try:
                    status.text = '正在继续扫描，请稍候…'
                    result = await asyncio.to_thread(service.resume_scan, uid,
                                                     management_access=has_management_access())
                    if not page_is_live():
                        return
                    await refresh_scan_progress()
                    if any(row.get('paused') or row.get('terminated') for row in result):
                        ui.notify('扫描已暂停，可稍后继续' if result[-1].get('paused') else '扫描已终止',
                                  type='warning')
                    else:
                        errors = [row['error'] for row in result if row.get('error')]
                        ui.notify('续算完成' if not errors else f'续算结束，{len(errors)} 个根目录失败',
                                  type='positive' if not errors else 'warning')
                        await refresh_scan_reports()
                except Exception as exc:
                    if page_is_live():
                        status.text = f'继续扫描失败：{exc}'
                        _error(exc)

            async def pause_scan_now():
                if await asyncio.to_thread(service.pause_scan, uid):
                    await refresh_scan_progress()
                    ui.notify('已请求暂停扫描', type='warning')
                else:
                    ui.notify('当前没有可暂停的扫描', type='warning')

            async def terminate_scan_now():
                if await asyncio.to_thread(service.terminate_scan, uid):
                    await refresh_scan_progress()
                    ui.notify('已请求终止扫描', type='warning')
                else:
                    ui.notify('当前没有可终止的扫描', type='warning')

            async def import_file(event):
                try:
                    raw = await event.file.read()
                    report = await asyncio.to_thread(service.import_registry, uid, raw,
                                                     management_access=has_management_access())
                    with ui.dialog() as result_dialog, ui.card().classes('w-[min(740px,94vw)]'):
                        label('导入扫描结果', 'section-title')
                        label(f"已恢复 {report['added']} 项；跳过无效路径 {len(report['missing'])} 项。", 'text-sm')
                        if report['missing']:
                            ui.code('\n'.join(report['missing'][:100])).classes('max-h-72 overflow-auto w-full')
                        ui.button('关闭', on_click=result_dialog.close)
                    result_dialog.open()
                    render_roots()
                    render_rules()
                except Exception as exc:
                    _error(exc)

            async def show_invalid():
                invalid = await asyncio.to_thread(service.invalid_datasets, uid)
                if not invalid:
                    ui.notify('没有路径失效的数据集')
                    return
                replacements = {}
                with ui.dialog() as dialog, ui.card().classes('w-[min(900px,95vw)] gap-3'):
                    label(f'处理失效数据集 · {len(invalid)} 项', 'section-title')
                    label('填写新目录路径可保留数据集及其标签；留空则在确认后删除。新路径必须在启用的数据根目录内。', 'text-sm soft')
                    label('迁移后建议暂时关闭“跳过已有”并重新扫描，以刷新文件统计和样本索引。', 'tiny soft')
                    with ui.column().classes('w-full max-h-[55vh] overflow-auto gap-3'):
                        for item in invalid:
                            with ui.column().classes('w-full border-b border-slate-100 pb-2 gap-1'):
                                label(f"{item['name']} · L{item['level']}", 'text-sm font-semibold')
                                label(item['path'], 'mono tiny soft path-clip w-full').tooltip(item['path'])
                                replacements[item['id']] = ui.input('新路径（留空则删除）').props('outlined dense').classes('w-full')

                    async def apply_resolution():
                        try:
                            values = {dataset_id: control.value or '' for dataset_id, control in replacements.items()}
                            report = await asyncio.to_thread(service.resolve_invalid_datasets, uid, values,
                                                             management_access=has_management_access())
                            dialog.close()
                            ui.notify(f"已保留并迁移 {report['moved']} 项，删除 {report['deleted']} 项")
                        except Exception as exc:
                            _error(exc)

                    with ui.row().classes('w-full justify-end'):
                        ui.button('取消', on_click=dialog.close).props('flat')
                        ui.button('确认处理', on_click=apply_resolution).props('color=negative')
                dialog.open()

            with ui.row().classes('items-center gap-2 flex-wrap'):
                scan_button = ui.button('立即扫描', icon='sync', on_click=scan_now).props('color=primary no-caps')
                scan_resume_button = ui.button('继续运行', icon='play_arrow',
                                               on_click=resume_scan_now).props('outline no-caps color=primary')
                scan_pause_button = ui.button('暂停任务', icon='pause_circle',
                                              on_click=pause_scan_now).props('outline no-caps')
                scan_terminate_button = ui.button('终止任务', icon='stop_circle',
                                                  on_click=terminate_scan_now).props('outline no-caps color=negative')
                ui.button('导出扫描结果', icon='download', on_click=lambda: ui.download.content(
                    service.export_registry(uid), 'dataset-scan-snapshot.json', 'application/json')).props('outline no-caps')
                ui.button('导入扫描结果', icon='upload_file',
                          on_click=lambda: uploader.run_method('pickFiles')).props('outline no-caps')
                with ui.element('div').classes('hidden'):
                    uploader = ui.upload(on_upload=import_file, auto_upload=True,
                                         max_file_size=50_000_000).props('accept=.json')
                ui.button('清除失效数据集', icon='delete_sweep', on_click=show_invalid).props('outline no-caps color=negative')
        with scan_card:
            ui.separator().classes('my-1')
            batch_progress_section(service, uid, 'scan')
            refresh_scan_reports = report_section('scan', '路径扫描报告')

        ui.element('div').props('id=metadata-section')
        label('元数据生成', 'text-xl font-semibold mt-9')
        label('结合目录、README、字段统计和分层样本生成可追溯的介绍与多维标签；配置只作用于当前账号。', 'tiny soft')
        label(f'批任务无总时长上限；单次 Endpoint 请求最多等待 '
              f'{service.config.metadata_timeout_seconds} 秒，失败会记录原因。', 'tiny soft')
        metadata_card = ui.column().classes('surface w-full p-5 mt-4 gap-3')
        with metadata_card:
            with ui.row().classes('items-center gap-3'):
                meta_group = ui.select(group_options, value=settings['metadata_llm_group_id'],
                                       label='LLM Endpoint Group').props('outlined dense clearable').classes('w-72')
                meta_concurrency = concurrency_control(
                    service, uid, meta_group, settings['metadata_llm_concurrency'])
                ui.button('配置 Group', icon='settings', on_click=lambda: ui.navigate.to('/configuration', new_tab=True)).props('flat dense no-caps')
            mode = ui.radio({'full': '全量数据集更新', 'missing': '跳过已构建元信息的数据集'},
                            value=settings['metadata_mode']).props('inline')

            def metadata_options():
                if meta_concurrency.value is None:
                    raise ValueError('请填写元数据生成最大并发数')
                return meta_group.value, mode.value, meta_concurrency.value

            async def save_metadata_config():
                try:
                    group_id, selected_mode, concurrency = metadata_options()
                    await asyncio.to_thread(service.save_metadata_options, uid, group_id,
                                            False, selected_mode, concurrency)
                    ui.notify('元数据任务配置已保存')
                except Exception as exc:
                    _error(exc)

            ui.button('保存元数据任务配置', icon='save', on_click=save_metadata_config).props(
                'outline no-caps').classes('self-start')

            with ui.dialog() as refresh_dialog, ui.card().classes('w-[min(520px,90vw)]'):
                label('全量生成元数据', 'section-title')
                label('将覆盖已有介绍和标签。是否保留当前快照？', 'soft text-sm')
                keep = ui.checkbox('保留当前快照', value=True)

                async def confirm_generate():
                    await submit_metadata(force=True, keep_snapshot=bool(keep.value))

                with ui.row().classes('w-full justify-end'):
                    ui.button('取消', on_click=refresh_dialog.close).props('flat')
                    confirm_generate_button = ui.button('确认生成', on_click=confirm_generate).props('color=primary')

            metadata_submitting = False
            async def submit_metadata(*, force: bool, keep_snapshot: bool = False):
                nonlocal metadata_submitting
                if metadata_submitting:
                    return
                metadata_submitting = True
                metadata_generate_button.disable()
                confirm_generate_button.disable()
                try:
                    group_id, selected_mode, concurrency = metadata_options()

                    def save_and_enqueue():
                        service.save_metadata_options(uid, group_id, False,
                                                      selected_mode, concurrency)
                        return service.enqueue_metadata(uid, force=force,
                                                        keep_snapshot=keep_snapshot,
                                                        management_access=has_management_access())

                    count = await asyncio.to_thread(save_and_enqueue)
                    if page_is_live():
                        refresh_dialog.close()
                        ui.notify(f'已加入 {count} 个元数据任务')
                except Exception as exc:
                    if page_is_live():
                        _error(exc)
                finally:
                    metadata_submitting = False
                    if page_is_live():
                        confirm_generate_button.enable()
                        await refresh_metadata_progress()

            async def generate_now():
                if mode.value == 'full':
                    refresh_dialog.open()
                    return
                await submit_metadata(force=False)

            async def import_metadata(event):
                try:
                    raw = await event.file.read()
                    report = await asyncio.to_thread(service.import_metadata, uid, raw,
                                                     management_access=has_management_access())
                    ui.notify(f"已导入 {report['imported']} 项元信息；跳过 {len(report['skipped'])} 项")
                except Exception as exc:
                    _error(exc)

            with ui.dialog() as terminate_metadata_dialog, ui.card().classes('w-[min(520px,90vw)] gap-3'):
                label('终止元数据生成？', 'section-title')
                label('将终止当前账号所有等待中、暂停中的元数据任务，并清除续算入口。正在调用 LLM 的任务会在本次请求结束后终止；已完成的结果保留。', 'soft text-sm')

                async def confirm_terminate_metadata():
                    report = await asyncio.to_thread(service.terminate_metadata, uid)
                    terminate_metadata_dialog.close()
                    await refresh_metadata_progress()
                    ui.notify(f"已终止 {report['queued_terminated']} 个等待／暂停任务；"
                              f"{report['running_stop_requested']} 个执行中任务已请求终止", type='warning')

                with ui.row().classes('w-full justify-end'):
                    ui.button('返回', on_click=terminate_metadata_dialog.close).props('flat')
                    ui.button('确认终止', on_click=confirm_terminate_metadata).props('color=negative')

            with ui.row().classes('gap-2 flex-wrap'):
                metadata_generate_button = ui.button('立即生成', icon='auto_awesome',
                                                     on_click=generate_now).props('color=primary no-caps')
                async def resume_metadata_now():
                    count = await asyncio.to_thread(service.resume_metadata, uid)
                    await refresh_metadata_progress()
                    ui.notify(f'已恢复 {count} 个原批次任务；后台将继续执行', type='positive')

                async def pause_metadata_now():
                    report = await asyncio.to_thread(service.pause_metadata, uid)
                    await refresh_metadata_progress()
                    ui.notify(f"已暂停 {report['queued_paused']} 个等待任务；"
                              f"{report['running_pause_requested']} 个执行中任务将在请求结束后暂停", type='warning')

                metadata_resume_button = ui.button('继续运行', icon='play_arrow',
                                                   on_click=resume_metadata_now).props('outline no-caps color=primary')
                metadata_pause_button = ui.button('暂停任务', icon='pause_circle',
                                                  on_click=pause_metadata_now).props('outline no-caps')
                metadata_terminate_button = ui.button('终止任务', icon='stop_circle',
                                                      on_click=terminate_metadata_dialog.open).props('outline no-caps color=negative')
                ui.button('导出所有数据集元信息', icon='download', on_click=lambda: ui.download.content(
                    service.export_metadata(uid), 'dataset-metadata.json', 'application/json')).props('outline no-caps')
                ui.button('导入所有数据集元信息', icon='upload_file',
                          on_click=lambda: metadata_uploader.run_method('pickFiles')).props('outline no-caps')
                with ui.element('div').classes('hidden'):
                    metadata_uploader = ui.upload(on_upload=import_metadata, auto_upload=True,
                                                  max_file_size=50_000_000).props('accept=.json')
            metadata_status = label('尚无元数据任务', 'tiny soft')
            metadata_progress = ui.linear_progress(value=0).classes('w-full')
            metadata_errors = label('', 'tiny text-red-700')
            with ui.row().classes('w-full items-center gap-3 mt-2'):
                failure_query_button = ui.button('查询识别失败的数据集', icon='search').props(
                    'outline dense no-caps')
                failure_query_status = label('可查询当前账号历次元数据任务的失败结果', 'tiny soft')
            failure_results = ui.column().classes('w-full gap-2')
            with ui.row().classes('w-full items-center justify-end gap-2'):
                failure_previous_button = ui.button('上一页', icon='chevron_left').props(
                    'flat dense no-caps')
                failure_page_label = label('', 'tiny soft')
                failure_next_button = ui.button('下一页', icon='chevron_right').props(
                    'flat dense no-caps')
            failure_previous_button.set_visibility(False)
            failure_next_button.set_visibility(False)
            failure_selections: dict[int, dict[int, tuple[int, object]]] = {}
            failure_unreg_target: dict = {'batch_id': None, 'dataset_ids': []}

            def render_failure_row(row: dict, selections: dict[int, tuple[int, object]]):
                with ui.column().classes('w-full gap-1 border-b border-slate-200 py-2 px-2'):
                    label(f"任务 #{row['job_id']} · 数据集 #{row['dataset_id']} · "
                          f"{row['dataset_name']} · {row['finished_at'] or '未结束'}",
                          'text-sm font-medium')
                    with ui.row().classes('w-full items-center gap-2'):
                        selected_checkbox = ui.checkbox(value=True).props('dense')
                        selections[row['job_id']] = (row['dataset_id'], selected_checkbox)
                        label(row['dataset_path'], 'mono text-xs break-all select-text')
                    label(row['error'] or '无错误信息', 'text-xs text-red-700 whitespace-pre-wrap break-all')

            def render_failure_batch(batch: dict):
                selections = failure_selections.setdefault(batch['batch_id'], {})
                with failure_results:
                    with ui.expansion(
                        f"批次 #{batch['batch_id']} · {batch['created_at']} · "
                        f"失败 {batch['failed_count']}/{batch['total']}",
                        icon='error_outline', value=False,
                    ).classes('w-full border rounded-lg'):
                        with ui.row().classes('w-full items-center gap-2 px-4 pt-3 flex-wrap'):
                            ui.button('取消注册数据集并一键加入扫描黑名单', icon='block',
                                      on_click=lambda batch_id=batch['batch_id']: open_failure_unreg(batch_id)).props(
                                          'outline dense no-caps color=negative')
                            label('仅处理本批次当前页已勾选的失败项。', 'tiny soft')
                        rows_holder = ui.column().classes('w-full gap-0 px-2')
                        row_page = {'offset': 0, 'has_more': batch['has_more_failures']}
                        row_page_label = label('', 'tiny soft px-3')

                        def show_failure_rows(rows: list[dict]):
                            rows_holder.clear()
                            selections.clear()
                            with rows_holder:
                                for row in rows:
                                    render_failure_row(row, selections)
                                if not rows:
                                    label('本页没有失败项，请返回上一页或重新查询', 'tiny soft')
                            row_page_label.text = f"第 {row_page['offset'] // 20 + 1} 页 · 每页最多 20 条"
                            row_previous_button.disable() if row_page['offset'] == 0 else row_previous_button.enable()
                            row_next_button.disable() if not row_page['has_more'] else row_next_button.enable()

                        async def change_failure_row_page(delta: int):
                            new_offset = max(0, row_page['offset'] + delta * 20)
                            row_previous_button.disable()
                            row_next_button.disable()
                            try:
                                page = await asyncio.to_thread(
                                    service.metadata_batch_failures, uid, batch['batch_id'],
                                    offset=new_offset, limit=20)
                                if not page_client.has_socket_connection:
                                    return
                                if page['items'] or new_offset == 0:
                                    row_page.update(offset=new_offset, has_more=page['has_more'])
                                    show_failure_rows(page['items'])
                            except Exception as exc:
                                if page_client.has_socket_connection:
                                    _error(exc)
                            finally:
                                if page_client.has_socket_connection:
                                    row_previous_button.disable() if row_page['offset'] == 0 else row_previous_button.enable()
                                    row_next_button.disable() if not row_page['has_more'] else row_next_button.enable()

                        with ui.row().classes('w-full items-center justify-end gap-2 px-3 pb-2'):
                            row_previous_button = ui.button(
                                '上一页', icon='chevron_left',
                                on_click=lambda: change_failure_row_page(-1)).props('flat dense no-caps')
                            row_next_button = ui.button(
                                '下一页', icon='chevron_right',
                                on_click=lambda: change_failure_row_page(1)).props('flat dense no-caps')
                        show_failure_rows(batch['failures'])

            failure_batch_offset = 0

            async def load_failure_batches(offset: int = 0):
                nonlocal failure_batch_offset
                failure_query_button.disable()
                failure_previous_button.disable()
                failure_next_button.disable()
                try:
                    report = await asyncio.to_thread(
                        service.metadata_failure_history, uid,
                        offset_batches=max(0, offset), limit_batches=5, failure_limit=20)
                    if not page_client.has_socket_connection:
                        return
                    failure_results.clear()
                    failure_selections.clear()
                    batches = report['batches']
                    for batch in batches:
                        render_failure_batch(batch)
                    failure_batch_offset = report['offset_batches']
                    failure_previous_button.set_visibility(bool(batches) and report['has_previous_batches'])
                    failure_next_button.set_visibility(bool(batches) and report['has_more_batches'])
                    failure_page_label.text = (
                        f'第 {failure_batch_offset // 5 + 1} 页 · 每页最多 5 个失败批次'
                        if batches else '')
                    failure_query_status.text = (
                        f'当前页 {len(batches)} 个失败批次；展开后每页显示 20 个数据集'
                        if batches else '没有找到失败记录')
                except Exception as exc:
                    if page_client.has_socket_connection:
                        _error(exc)
                finally:
                    if page_client.has_socket_connection:
                        failure_query_button.enable()
                        failure_previous_button.enable()
                        failure_next_button.enable()

            async def query_failure_batches():
                await load_failure_batches(0)

            async def load_previous_failure_batches():
                await load_failure_batches(failure_batch_offset - 5)

            async def load_next_failure_batches():
                await load_failure_batches(failure_batch_offset + 5)

            failure_query_button.on_click(query_failure_batches)
            failure_previous_button.on_click(load_previous_failure_batches)
            failure_next_button.on_click(load_next_failure_batches)
            with ui.dialog() as failure_unreg_dialog, ui.card().classes('w-[min(600px,92vw)] gap-3'):
                label('取消注册并加入扫描黑名单？', 'section-title')
                label('仅删除平台中的注册信息及其子数据集记录，并将所选路径加入扫描黑名单；原磁盘目录和文件完全不变。相关识别历史会随注册记录删除。',
                      'text-sm soft')
                failure_unreg_count = label('', 'text-sm font-medium')

                async def confirm_failure_unreg():
                    selected_ids = failure_unreg_target['dataset_ids']
                    failure_unreg_confirm_button.disable()
                    try:
                        report = await asyncio.to_thread(service.unregister_and_blacklist, uid, selected_ids,
                                                         management_access=has_management_access())
                        failure_unreg_dialog.close()
                        ui.notify(f"已取消注册 {report['unregistered']} 个数据集；"
                                  f"{report['selected']} 个所选路径已加入扫描黑名单", type='positive')
                        await load_failure_batches(0)
                        render_rules()
                    except Exception as exc:
                        _error(exc)
                    finally:
                        failure_unreg_confirm_button.enable()

                with ui.row().classes('w-full justify-end'):
                    ui.button('取消', on_click=failure_unreg_dialog.close).props('flat')
                    failure_unreg_confirm_button = ui.button('确认执行', on_click=confirm_failure_unreg).props('color=negative')

            def open_failure_unreg(batch_id: int):
                selected_ids = sorted({dataset_id for dataset_id, control in
                                       failure_selections.get(batch_id, {}).values() if control.value})
                if not selected_ids:
                    ui.notify('请先勾选本批次失败列表中的数据集', type='warning')
                    return
                failure_unreg_target.update(batch_id=batch_id, dataset_ids=selected_ids)
                failure_unreg_count.text = (f'批次 #{batch_id} 已选 {len(selected_ids)} 个不同数据集；'
                                            '其已注册子数据集也会取消注册。')
                failure_unreg_dialog.open()
            def update_metadata_progress(state):
                total = state['total']
                completed = state['done'] + state['failed'] + state['terminated']
                metadata_progress.value = completed / total if total else 0
                metadata_status.text = (f"本批任务 {completed}/{total} · 成功 {state['done']} · "
                                        f"失败 {state['failed']} · 已终止 {state['terminated']} · 已暂停 {state['paused']} · "
                                        f"正在执行 {state['running']} · "
                                        f"等待 {state['pending']}") if total else '尚无元数据任务'
                can_resume = bool(state['resumable'] or state['paused_control'])
                metadata_resume_button.disable() if not can_resume else metadata_resume_button.enable()
                metadata_pause_button.disable() if not state['active'] or state['paused_control'] else metadata_pause_button.enable()
                metadata_terminate_button.disable() if not (state['active'] or can_resume) else metadata_terminate_button.enable()
                metadata_generate_button.disable() if can_resume or metadata_submitting else metadata_generate_button.enable()
                metadata_errors.text = '；'.join(
                    f"{item['dataset_name']}：{item['error']}" for item in state.get('failures', []))

            async def refresh_metadata_progress():
                state = await asyncio.to_thread(service.metadata_progress, uid)
                if page_client.has_socket_connection:
                    update_metadata_progress(state)

            ui.timer(10, refresh_metadata_progress)
            ui.timer(0.05, refresh_metadata_progress, once=True)

        with metadata_card:
            ui.separator().classes('my-1')
            batch_progress_section(service, uid, 'metadata')
            refresh_metadata_reports = report_section('metadata', '元数据生成任务报告')
        ui.timer(30, refresh_metadata_reports)

        manual_dataset_section(service, uid)
        registration_workflow_section(service, uid)

