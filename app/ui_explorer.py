"""Compact, resizable directory and dataset explorers."""

from __future__ import annotations

import asyncio
import json
import math
import time
from collections import Counter
from pathlib import Path
from urllib.parse import quote

from nicegui import ui

from .dataset_filters import (auto_expansion_paths, creation_time_hit, dataset_hit, facet_counts,
                              facet_dimension_counts, level_hit, prepare_dataset_filters, tree_children)
from .metadata_schema import load_metadata_spec
from .ui_lineage import lineage_design_view
from .readers import format_text_preview, preview_text, preview_text_head, sample_dataset, sample_file
from .scanner import format_of, is_data_file, is_under
from .services import PlatformService
from .diagnostics import logger as diagnostic_logger, timed_stage
from .ui_common import format_bytes, has_management_access, label, shell


def dataset_tag_badges(dataset: dict, dimensions: dict) -> list[tuple[str, str, float | None]]:
    """Pair assigned tag values with their recorded per-value confidence."""
    try:
        tags = json.loads(dataset.get('tags_json') or '{}')
    except (TypeError, ValueError):
        return []
    if not isinstance(tags, dict):
        return []
    try:
        metadata = json.loads(dataset.get('metadata_details_json') or '{}')
    except (TypeError, ValueError):
        metadata = {}
    details = metadata.get('tag_details') if isinstance(metadata, dict) else None
    details = details if isinstance(details, dict) else {}
    badges = []
    for dimension, values in tags.items():
        if not isinstance(values, list):
            continue
        entries = details.get(dimension)
        by_value = {str(entry.get('value')): entry for entry in entries if isinstance(entry, dict)} \
            if isinstance(entries, list) else {}
        title = dimensions.get(dimension, {}).get('label', dimension)
        for value in values:
            detail = by_value.get(str(value))
            try:
                confidence = float(detail['confidence']) if detail is not None else None
                if confidence is not None and not math.isfinite(confidence):
                    confidence = None
            except (KeyError, TypeError, ValueError):
                confidence = None
            badges.append((title, str(value), confidence))
    return badges


def explorer_page(service: PlatformService, *, initial_view: str = 'dataset',
                  initial_dimension: str | None = None, initial_tag: str | None = None):
    user, main = shell(service, '/directory', '目录探索', '切换原始目录、数据集层级与数据血缘视角。')
    if not user:
        return
    uid = user['id']
    page_started = time.monotonic()
    with timed_stage('/directory', 'roots', uid):
        roots = service.roots(uid)
    selected: dict = {}
    with timed_stage('/directory', 'datasets_query', uid):
        dataset_items = service.datasets_for_exploration(uid)
    with timed_stage('/directory', 'filters_prepare', uid):
        prepare_dataset_filters(dataset_items)
    endpoint_groups = service.endpoint_groups(uid)
    group_options = {item['id']: item['name'] for item in endpoint_groups}
    settings = service.settings(uid)
    default_group_id = settings.get('metadata_llm_group_id')
    if default_group_id not in group_options:
        default_group_id = endpoint_groups[0]['id'] if endpoint_groups else None
    chat_messages: list[dict[str, str]] = []
    schema, _ = load_metadata_spec(service.config)
    applied_filters: dict[str, set[str]] = {}
    applied_exclusions: dict[str, set[str]] = {}
    if initial_view not in {'raw', 'dataset'}:
        initial_view = 'dataset'
    if initial_view == 'dataset' and initial_dimension in schema['dimensions'] and initial_tag:
        applied_filters[initial_dimension] = {initial_tag}
    facet_controls: dict[str, list[tuple[str, object, object]]] = {}
    render_revision = 0
    lineage_ready = False
    facet_cache: dict[tuple[str, int, str], tuple[int, dict, dict]] = {}
    creation_filter_now = {'value': time.time()}
    context_path = {'value': ''}
    context_dataset_id = {'value': None}
    main.classes('explorer-main')

    with main:
        if not roots:
            label('还没有数据根目录，请到“数据集识别”添加并扫描。', 'empty-box surface w-full mt-4')
            return
        with ui.row().classes('explorer-toolbar w-full items-center gap-3 mt-3 mb-2'):
            view = ui.toggle({'raw': '原始目录', 'dataset': '数据集层级',
                              'lineage': '数据血缘'}, value=initial_view).props('dense no-caps')
            label(f'全部根目录 · {len(roots)}', 'text-xs soft')
            query = ui.input(placeholder='搜索名称、路径或标签；保留命中项的父级').props(
                'outlined dense clearable debounce=350').classes('flex-1 min-w-52')
            ai_button = ui.button('AI Chat', icon='auto_awesome',
                                  on_click=lambda: toggle_chat()).props('outline dense no-caps')
            ai_button.set_visibility(initial_view == 'dataset')
        with ui.column().classes('surface w-full p-2 gap-1 mb-2') as filter_area:
            with ui.row().classes('w-full items-center gap-2 flex-nowrap'):
                label('显示到', 'tiny soft shrink-0')
                level_filter = ui.toggle({1: 'L1', 2: 'L2', 3: 'L3', 4: 'L4'},
                                         value=4).props('dense no-caps').classes('shrink-0')
                label('文件夹时间', 'tiny soft shrink-0')
                time_filter = ui.select({'all': '全部', 'week': '近1周',
                                         'month': '近1月', 'year': '近1年'}, value='all').props(
                    'outlined dense options-dense').classes('w-28 shrink-0')
                facet_summary = label('', 'tiny soft whitespace-nowrap shrink-0')
                facet_overview = ui.row().classes('items-center gap-2 flex-nowrap flex-1 min-w-0 overflow-x-auto whitespace-nowrap')
                with ui.button(icon='help_outline').props('flat round dense size=xs').classes('facet-help-button'):
                    with ui.tooltip().classes('facet-help-tooltip'):
                        label('标签筛选规则', 'font-semibold')
                        label('“或”：同一维度命中任意勾选值；不同维度之间取“且”。')
                        label('“×”：含任一剔除值即排除，且同一枚举不能同时“或”与“×”。')
                        label('仅筛选 L1 至当前所选层级；未命中的父节点可能保留作路径。')
                        label('手动展开节点会显示全部直接子集，不受当前筛选限制；每次加载 80 项。')
                        label('勾选后点击“应用筛选”生效。')
                expand_button = ui.button('展开', icon='expand_more', on_click=lambda: toggle_facets()).props(
                    'flat dense no-caps size=sm').classes('shrink-0')
            time_status = label('', 'tiny soft')
            with ui.column().classes('w-full gap-2 pt-2') as facet_details:
                facet_holder = ui.row().classes('facet-dimension-strip')
                with ui.row().classes('facet-actions w-full items-center justify-end gap-1'):
                    ui.button('应用筛选', icon='filter_alt', on_click=lambda: apply_facets()).props('outline dense no-caps')
                    ui.button('清空', icon='filter_alt_off', on_click=lambda: clear_facets()).props('flat dense no-caps')
            facet_details.set_visibility(False)
        filter_area.set_visibility(initial_view == 'dataset')
        with ui.splitter(value=30, limits=(20, 75)).classes('explorer-splitter') as splitter:
            with splitter.before:
                with ui.column().classes('explorer-pane tree-panel w-full gap-0') as tree_panel:
                    with ui.row().classes('w-full items-center justify-between px-1'):
                        label('我的 Group', 'text-xs font-semibold')
                        ui.icon('folder_special', size='17px').classes('text-blue-600')
                    group_holder = ui.column().classes('w-full gap-0')
                    with ui.element('div').classes('tree-section w-full'):
                        with ui.row().classes('w-full items-center justify-between px-1'):
                            tree_title = label(
                                '数据集层级树' if initial_view == 'dataset' else '原始目录树',
                                'text-xs font-semibold',
                            )
                            name_language = ui.toggle({'zh': '中文', 'en': 'EN'}, value='zh').props(
                                'dense no-caps size=xs').classes('ml-auto')
                            ui.icon('account_tree', size='17px').classes('text-blue-600')
                        name_language.set_visibility(initial_view == 'dataset')
                        tree_status = label('', 'tiny soft px-1 my-1')
                        tree_holder = ui.column().classes('w-full gap-0')
                    with ui.context_menu():
                        ui.menu_item('复制绝对路径', on_click=lambda: ui.clipboard.write(context_path['value']))
                        if has_management_access():
                            ui.menu_item('删除注册数据集及其子集',
                                         on_click=lambda: open_delete_dialog())

                    with ui.dialog() as delete_dialog, ui.card().classes('w-[min(600px,92vw)] gap-3'):
                        label('删除注册数据集及其子集？', 'section-title')
                        delete_path = label('', 'mono text-xs break-all')
                        label('将移除该数据集及其所有子集的平台注册信息、元数据和识别结果，'
                              '并加入扫描黑名单，防止后续扫描重新注册。真实目录和文件不会删除。', 'text-sm soft')

                        async def confirm_delete():
                            if not has_management_access():
                                ui.notify('仅使用管理密码登录的用户可操作', type='negative')
                                delete_dialog.close()
                                return
                            dataset_id = context_dataset_id['value']
                            if dataset_id is None:
                                return
                            try:
                                report = await asyncio.to_thread(
                                    service.delete_registered_subtree, uid, dataset_id,
                                    management_access=True)
                                delete_dialog.close()
                                dataset_items[:] = service.datasets_for_exploration(uid)
                                prepare_dataset_filters(dataset_items)
                                facet_cache.clear()
                                if selected.get('dataset_id') not in {item['id'] for item in dataset_items}:
                                    selected.clear()
                                    update_chat_context()
                                    detail_nav.set_visibility(False)
                                    detail_holder.classes(remove='has-detail-nav')
                                    detail_holder.clear()
                                    with detail_holder:
                                        label('内容显示区', 'section-title')
                                        label('从左侧选择目录、文件或数据集。', 'soft text-xs')
                                render_groups()
                                render_facets()
                                await render_tree()
                                if report['asset_cleanup_errors']:
                                    ui.notify(f"已删除 {report['unregistered']} 个注册数据集；"
                                              '部分平台标注资产清理失败，请检查服务日志', type='warning')
                                else:
                                    ui.notify(f"已删除 {report['unregistered']} 个注册数据集及其结果；原文件未改动",
                                              type='positive')
                            except Exception as exc:
                                ui.notify(str(exc), type='negative')

                        with ui.row().classes('w-full justify-end'):
                            ui.button('取消', on_click=delete_dialog.close).props('flat')
                            ui.button('确认删除', on_click=confirm_delete).props('color=negative')

                    def open_delete_dialog():
                        if not has_management_access():
                            ui.notify('仅使用管理密码登录的用户可操作', type='negative')
                            return
                        if context_dataset_id['value'] is None:
                            ui.notify('请在数据集层级树的数据集节点上右键', type='warning')
                            return
                        delete_path.text = context_path['value']
                        delete_dialog.open()

                    def select_context_path(event):
                        args = event.args if isinstance(event.args, dict) else {}
                        context_path['value'] = args.get('path', '')
                        context_dataset_id['value'] = args.get('dataset_id') if view.value == 'dataset' else None

                    tree_panel.on('contextmenu', select_context_path, js_handler='''(event) => {
                        const target = event.target.closest('[data-copy-path]');
                        const dataset = event.target.closest('[data-dataset-id]');
                        emit({path: target ? decodeURIComponent(target.getAttribute('data-copy-path')) : '',
                              dataset_id: dataset ? Number(dataset.getAttribute('data-dataset-id')) : null});
                    }''')
            with splitter.after:
                with ui.row().classes('explorer-right w-full h-full flex-nowrap gap-0'):
                    with ui.element('div').classes('explorer-detail-wrap'):
                        with ui.column().classes('explorer-pane detail-panel w-full gap-1') as detail_holder:
                            label('内容显示区', 'section-title')
                            label('从左侧选择目录、文件或数据集。', 'soft text-xs')
                        with ui.column().classes('detail-quick-nav gap-1') as detail_nav:
                            for icon, title, anchor in (
                                ('vertical_align_top', '顶部', 'dataset-detail-top'),
                                ('article', '数据介绍', 'dataset-detail-intro'),
                                ('view_list', '样本预览', 'dataset-detail-samples'),
                            ):
                                ui.button(icon=icon, on_click=lambda target=anchor: ui.run_javascript(
                                    f"document.getElementById('{target}')?.scrollIntoView({{behavior:'smooth',block:'start'}})"
                                )).props('flat round dense size=xs').classes('detail-quick-button').tooltip(title)
                        detail_nav.set_visibility(False)
                    with ui.column().classes('ai-chat-panel h-full gap-2') as chat_panel:
                        with ui.row().classes('w-full items-center gap-2'):
                            ui.icon('auto_awesome', size='19px').classes('text-blue-600')
                            label('AI Chat', 'section-title')
                            ui.space()
                            ui.button(icon='close', on_click=lambda: close_chat()).props('flat round dense')
                        chat_group = ui.select(group_options, value=default_group_id,
                                               label='Endpoint Group').props(
                            'outlined dense').classes('w-full')
                        chat_context = label('当前未选择数据集，将基于全部数据集回答。', 'tiny soft')
                        chat_holder = ui.column().classes('ai-chat-messages w-full gap-2')
                        with ui.row().classes('w-full gap-1 flex-wrap'):
                            ui.button('推荐后训练数据', on_click=lambda: ask_preset(
                                '我想提升后训练效果，请结合已有数据集给我推荐，并说明分别适合哪些训练场景。')).props(
                                'flat dense no-caps size=sm')
                            ui.button('评价当前数据集', on_click=lambda: ask_preset(
                                '请评价当前打开的数据集是否适合用于 SFT，并说明依据、风险和下一步检查建议。')).props(
                                'flat dense no-caps size=sm')
                        with ui.row().classes('w-full items-end gap-1 flex-nowrap'):
                            chat_input = ui.textarea(placeholder='描述你的数据需求…').props(
                                'outlined dense autogrow maxlength=4000 rows=1').classes('flex-1')
                            send_button = ui.button(icon='send').props('color=primary round')
                    chat_panel.set_visibility(False)
        lineage_area = ui.column().classes('w-full flex-1 min-h-0 gap-0')
        lineage_area.set_visibility(False)

    def header(name: str, path: str, *, summary: str = '', dataset_id: int | None = None,
               tag_badges: list[tuple[str, str, float | None]] | None = None):
        with ui.column().classes('detail-header w-full gap-1'):
            with ui.row().classes('detail-title-line w-full items-center gap-2'):
                ui.icon('dataset' if selected['kind'] == 'dataset' else 'folder' if selected['kind'] == 'directory' else 'description',
                        size='19px').classes('text-blue-600')
                label(name, 'text-base font-bold min-w-0 path-clip').tooltip(path)
                if dataset_id is not None:
                    favorite = ui.button(
                        icon='star' if service.is_favorite(uid, dataset_id) else 'star_border',
                    ).props('flat round dense size=sm color=amber').classes('shrink-0').tooltip(
                        '点击收藏或取消收藏')

                    def toggle_favorite():
                        active = service.toggle_favorite(uid, dataset_id)
                        favorite.props(f"icon={'star' if active else 'star_border'}")
                        ui.notify('已收藏' if active else '已取消收藏')

                    favorite.on_click(toggle_favorite)
                if tag_badges:
                    with ui.row().classes('detail-tag-list'):
                        for dimension, value, confidence in tag_badges:
                            confidence_text = f'{confidence:.0%}' if confidence is not None else '未记录'
                            label(f'{dimension} · {value} · {confidence_text}', 'detail-tag-badge').tooltip(
                                f'{dimension}：{value}；可信度{confidence_text}')
                if summary:
                    label(summary, 'tiny soft w-full pl-7' if tag_badges else 'tiny soft ml-auto')
            with ui.row().classes('w-full min-w-0 items-center gap-1 flex-nowrap'):
                label(path, 'mono soft path-clip flex-1 min-w-0').tooltip(path)

                def copy_path():
                    ui.clipboard.write(path)
                    ui.notify('已复制绝对路径', type='positive')

                ui.button(icon='content_copy', on_click=copy_path).props(
                    'flat round dense size=xs').classes('shrink-0').tooltip('复制绝对路径')

    async def show_dataset(item: dict):
        tag_badges = dataset_tag_badges(service.dataset(uid, item['id']), schema['dimensions'])
        selected.update(kind='dataset', path=item['path'], dataset_id=item['id'])
        update_chat_context()
        detail_nav.set_visibility(True)
        detail_holder.classes(add='has-detail-nav')
        detail_holder.clear()
        with detail_holder:
            with ui.element('div').props('id=dataset-detail-top').classes('w-full'):
                header(display_name(item), item['path'], summary=f"L{item['level']} · {format_bytes(item['total_bytes'])} · {item['file_count']} 文件",
                       dataset_id=item['id'], tag_badges=tag_badges)
            if item.get('name_zh') and item['name_zh'] != item['name']:
                label(f"中文：{item['name_zh']} · 英文：{item['name']}", 'tiny soft break-all')
            with ui.dialog() as unreg_dialog, ui.card().classes('w-[min(600px,92vw)] gap-3'):
                label('取消注册并加入扫描黑名单？', 'section-title')
                label(item['path'], 'mono text-xs break-all')
                label('会移除该路径及其已注册子数据集的平台注册信息，并阻止后续扫描重新注册；不会删除或修改原磁盘文件。', 'text-sm soft')

                async def do_unreg():
                    if not has_management_access():
                        ui.notify('仅使用管理密码登录的用户可操作', type='negative')
                        return
                    try:
                        report = await asyncio.to_thread(service.unregister_and_blacklist, uid, [item['id']],
                                                         management_access=has_management_access())
                        unreg_dialog.close()
                        dataset_items[:] = service.datasets_for_exploration(uid)
                        selected.clear()
                        update_chat_context()
                        detail_nav.set_visibility(False)
                        detail_holder.classes(remove='has-detail-nav')
                        detail_holder.clear()
                        with detail_holder:
                            label('已取消注册并加入扫描黑名单', 'section-title')
                        render_groups()
                        render_facets()
                        await render_tree()
                        ui.notify(f"已取消注册 {report['unregistered']} 个数据集；原文件未改动", type='positive')
                    except Exception as exc:
                        ui.notify(str(exc), type='negative')

                with ui.row().classes('w-full justify-end'):
                    ui.button('取消', on_click=unreg_dialog.close).props('flat')
                    ui.button('确认执行', on_click=do_unreg).props('color=negative')
            with ui.row().classes('detail-actions w-full mt-2'):
                ui.button('Add Group', icon='create_new_folder', on_click=group_dialog).props('outline dense no-caps')
                ui.button('介绍 · README · 标签', icon='open_in_new', on_click=lambda: ui.navigate.to(
                    f"/details/{item['id']}", new_tab=True)).props('flat dense no-caps')
                if has_management_access():
                    ui.button('一键取消注册并加入黑名单', icon='block', on_click=unreg_dialog.open).props(
                        'outline dense no-caps color=negative')
            with ui.column().props('id=dataset-detail-intro').classes('w-full gap-1 mt-3'):
                label('数据介绍', 'section-title')
                if item['description']:
                    ui.markdown(item['description']).classes('dataset-markdown w-full text-sm')
                else:
                    label('暂无数据介绍。', 'soft text-xs')
            with ui.row().props('id=dataset-detail-samples').classes('w-full items-center justify-between gap-2 flex-wrap mt-3 mb-1'):
                with ui.row().classes('items-center gap-2'):
                    label('随机样本 · Row Inspector', 'text-sm font-semibold')
                    refresh_button = ui.button('重新抽样', icon='shuffle').props('outline dense no-caps size=sm')
                count = ui.select([8, 20, 100], value=8).props('dense outlined').classes('w-24')
            sample_holder = ui.column().classes('w-full gap-2')
            with sample_holder:
                label('正在读取少量样本…', 'soft text-xs')
            sampling = {'busy': False, 'loaded': False}

            async def load_samples():
                if sampling['busy']:
                    return
                sampling['busy'] = True
                refresh_button.disable()
                try:
                    result = await asyncio.to_thread(sample_dataset, item, int(count.value))
                    display_records = []
                    seen_text_paths = set()
                    for record in result['records']:
                        kind = format_of(record['file'])
                        if kind in {'txt', 'txt.zst', 'txt.zsd', 'json', 'json.zst', 'json.zsd'}:
                            if record['path'] in seen_text_paths:
                                continue
                            seen_text_paths.add(record['path'])
                            path = service.resolve_user_path(uid, record['path'])
                            if not is_under(path, Path(item['path']).resolve()):
                                continue
                            preview = await asyncio.to_thread(preview_text_head, path)
                            display_records.append((record['file'], preview['text'], True, preview['truncated']))
                        else:
                            display_records.append((record['file'], record['record'], False, False))
                    # Keep the existing samples in place while reading. Clearing them early
                    # shrinks the scrollable pane and makes the browser jump toward the top.
                    scroll_top = await ui.run_javascript(
                        "document.querySelector('.detail-panel')?.scrollTop ?? 0")
                    sample_holder.clear()
                    with sample_holder:
                        if any(is_text for _, _, is_text, _ in display_records):
                            label('文本文件显示原文前 100 行（最多读取 1 MiB）；JSONL/NDJSON 与 Parquet 保持随机抽样。', 'tiny soft')
                        else:
                            label(result['scope'], 'tiny soft')
                        for index, (filename, content, is_text, truncated) in enumerate(display_records, 1):
                            with ui.column().classes('record-card gap-1'):
                                label(f"#{index} · {filename}" + (' · 已达到 1 MiB 读取上限' if truncated else ''), 'tiny soft')
                                if is_text:
                                    wrap_toggle = ui.switch('自动换行', value=True).props('dense')
                                    raw_code = ui.code(content or '文件为空。', language='text').classes('record-code')
                                    wrap_toggle.on_value_change(
                                        lambda event, code=raw_code: code.classes(remove='raw-no-wrap')
                                        if event.value else code.classes(add='raw-no-wrap'))
                                else:
                                    ui.code(json.dumps(content, ensure_ascii=False, indent=2), language='json').classes('w-full')
                        if not display_records:
                            label('没有读取到可展示的样本。', 'soft text-xs')
                    sampling['loaded'] = True
                    await ui.run_javascript(f'''
                        new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => {{
                            const panel = document.querySelector('.detail-panel');
                            if (panel) panel.scrollTop = {scroll_top};
                            resolve();
                        }})))
                    ''')
                except Exception as exc:
                    if sampling['loaded']:
                        ui.notify(str(exc), type='negative')
                    else:
                        sample_holder.clear()
                        with sample_holder:
                            label(str(exc), 'text-red-600 text-xs')
                finally:
                    sampling['busy'] = False
                    refresh_button.enable()

            refresh_button.on_click(load_samples)
            ui.timer(0.05, load_samples, once=True)

    def show_directory(path: str):
        selected.update(kind='directory', path=path, dataset_id=None)
        update_chat_context()
        detail_nav.set_visibility(False)
        detail_holder.classes(remove='has-detail-nav')
        detail_holder.clear()
        with detail_holder:
            header(Path(path).name or path, path)
            with ui.row().classes('detail-actions w-full mt-2'):
                ui.button('Add Group', icon='create_new_folder', on_click=group_dialog).props('outline dense no-caps')
            label('展开左侧目录查看文件；文件内容只在点击时读取。', 'soft text-xs mt-2')

    async def show_file(path: str):
        selected.update(kind='file', path=path, dataset_id=None)
        update_chat_context()
        detail_nav.set_visibility(False)
        detail_holder.classes(remove='has-detail-nav')
        detail_holder.clear()
        with detail_holder:
            header(Path(path).name, path)
            preview_holder = ui.column().classes('w-full gap-2 mt-2')
            with preview_holder:
                label('正在读取文件预览…', 'soft text-xs')
        try:
            resolved = service.resolve_user_path(uid, path)
            if not resolved.is_file():
                raise ValueError('文件不存在')
            if resolved.suffix.lower() == '.pdf':
                preview_url = f'/api/raw-pdf?path={quote(str(resolved), safe="")}'
                preview_holder.clear()
                with preview_holder:
                    label(f'PDF 文档 · {format_bytes(resolved.stat().st_size)}', 'tiny soft')
                    label('使用浏览器 PDF 阅读器预览；如浏览器不支持内嵌显示，可在新标签页打开。', 'tiny soft')
                    ui.element('iframe').props(f'src={preview_url} loading=lazy title=PDF预览').classes(
                        'pdf-preview-frame')
                    ui.link('在新标签页打开 PDF', preview_url, new_tab=True).classes('text-xs')
                return
            sampled_data = is_data_file(resolved.name) and resolved.name.lower().endswith(('.parquet', '.zst', '.zsd'))
            if sampled_data:
                rows, scope = await asyncio.to_thread(sample_file, resolved, 8)
                output = '\n'.join(json.dumps(row, ensure_ascii=False, indent=2) for row in rows)
                summary = scope
            else:
                result = await asyncio.to_thread(preview_text, resolved, service.config.max_preview_bytes)
                output = result['text']
                summary = f"{format_bytes(result['size'])} · 仅显示前 {format_bytes(service.config.max_preview_bytes)}" if result['truncated'] else format_bytes(result['size'])
            preview_holder.clear()
            with preview_holder:
                label(summary, 'tiny soft')
                lower = resolved.name.lower()
                current_text = {'value': output or '文件为空，或没有可读样本。'}
                is_json = lower.endswith(('.json', '.jsonl', '.ndjson'))

                with ui.row().classes('text-preview-toolbar flex-wrap'):
                    wrap_toggle = ui.switch('自动换行', value=True).props('dense')
                    whitespace_toggle = ui.switch('显示空白字符', value=False).props('dense')
                    format_button = ui.button('格式化', icon='data_object').props(
                        'outline dense no-caps') if is_json else None
                    ui.space()
                    copy_button = ui.button('复制全文', icon='content_copy').props('flat dense no-caps size=sm')

                language = 'JSON' if sampled_data or is_json else None
                editor = ui.codemirror(
                    current_text['value'], language=language,
                    line_wrapping=True, highlight_whitespace=False,
                ).classes('text-preview-editor')
                editor.disable()

                def display(text: str):
                    current_text['value'] = text or '文件为空，或没有可读样本。'
                    editor.set_value(current_text['value'])

                def toggle_whitespace(event):
                    if event.value:
                        editor.props('highlight-whitespace')
                    else:
                        editor.props(remove='highlight-whitespace')

                def copy_preview():
                    ui.clipboard.write(current_text['value'])
                    ui.notify('已复制当前预览内容', type='positive')

                wrap_toggle.on_value_change(lambda event: editor.set_line_wrapping(bool(event.value)))
                whitespace_toggle.on_value_change(toggle_whitespace)
                copy_button.on_click(copy_preview)

                if format_button:
                    def toggle_format():
                        if format_button.text == '格式化':
                            try:
                                display(format_text_preview(output, resolved.name))
                                format_button.text = '显示原文'
                            except ValueError as exc:
                                ui.notify(str(exc), type='warning')
                        else:
                            display(output)
                            format_button.text = '格式化'

                    format_button.on_click(toggle_format)
        except Exception as exc:
            preview_holder.clear()
            with preview_holder:
                label(str(exc), 'text-red-600 text-xs')

    def group_dialog():
        if selected.get('kind') not in {'directory', 'dataset'}:
            ui.notify('请先选择目录或数据集', type='warning')
            return
        groups = service.groups(uid)
        with ui.dialog() as dialog, ui.card().classes('w-[min(500px,92vw)] gap-3'):
            label('加入 Group', 'section-title')
            label(selected['path'], 'mono soft path-clip w-full').tooltip(selected['path'])
            action = ui.toggle(['加入现有 Group', '新建 Group'], value='加入现有 Group' if groups else '新建 Group')
            with ui.column().classes('w-full gap-2') as existing_area:
                target_group = ui.select({group['id']: group['name'] for group in groups},
                                         value=groups[0]['id'] if groups else None, label='选择 Group').props('outlined dense').classes('w-full')
            with ui.column().classes('w-full gap-2') as new_area:
                name = ui.input('新 Group 名称').props('outlined dense').classes('w-full')
                parent = ui.select({0: '顶层', **{group['id']: group['name'] for group in groups}},
                                   value=0, label='上级 Group').props('outlined dense').classes('w-full')

            def switch_action():
                existing_area.set_visibility(action.value == '加入现有 Group' and bool(groups))
                new_area.set_visibility(action.value == '新建 Group')

            action.on_value_change(lambda _: switch_action())
            switch_action()

            def save():
                try:
                    group_id = (service.create_group(uid, name.value or '', parent.value or None)
                                if action.value == '新建 Group' else target_group.value)
                    if not group_id:
                        raise ValueError('请选择 Group')
                    service.add_group_item(uid, int(group_id), selected['path'], selected['kind'])
                    dialog.close()
                    render_groups()
                    ui.notify('已加入 Group')
                except Exception as exc:
                    ui.notify(str(exc), type='negative')

            with ui.row().classes('w-full justify-end'):
                ui.button('取消', on_click=dialog.close).props('flat')
                ui.button('确认', on_click=save).props('color=primary')
        dialog.open()

    def compact_size(size: int | None) -> str:
        amount = float(size or 0)
        for unit in ('B', 'K', 'M', 'G', 'T', 'P'):
            if amount < 1024 or unit == 'P':
                return f'{amount:.0f}{unit}'
            amount /= 1024
        return '0B'

    def display_name(item: dict) -> str:
        return (item.get('name_zh') or item['name']) if name_language.value == 'zh' else item['name']

    def dataset_label(item: dict, on_click=None):
        name = display_name(item)
        with ui.element('span').classes('dataset-tree-label'):
            if on_click:
                button = ui.button(name, on_click=on_click).props(
                    'flat dense no-caps size=sm').classes('min-w-0 path-clip')
                button.props['title'] = name
            else:
                name_label = label(name, 'dataset-tree-name text-xs path-clip')
                name_label.props['title'] = name
            with ui.element('span').classes('dataset-tree-badges'):
                if item.get('has_quality_report'):
                    icon = ui.icon('fact_check', size='13px').classes('text-emerald-600 shrink-0')
                    icon.props['title'] = '已有质量识别报告'
                if item.get('has_content_report'):
                    icon = ui.icon('analytics', size='13px').classes('text-indigo-600 shrink-0')
                    icon.props['title'] = '已有内容识别报告'
                level_label = label(f"L{item['level']}", 'dataset-tree-level')
                level_label.props['title'] = f"第 {item['level']} 层数据集"
                with ui.element('span').classes('dataset-tree-size') as size_holder:
                    size_holder.props['title'] = f"总容量约 {format_bytes(item['total_bytes'])}"
                    label(compact_size(item['total_bytes']))

    def path_target(element, path: str, dataset_id: int | None = None):
        element.props['data-copy-path'] = quote(path, safe='')
        if dataset_id is not None:
            element.props['data-dataset-id'] = str(dataset_id)

    def filter_hit(item: dict) -> bool:
        return (creation_time_hit(item, time_filter.value, creation_filter_now['value'])
                and dataset_hit(item, query.value or '', level_filter.value,
                                applied_filters, applied_exclusions))

    def render_facets():
        facet_overview.clear()
        facet_holder.clear()
        facet_controls.clear()
        key = ((query.value or '').strip().lower(), int(level_filter.value), time_filter.value)
        if key not in facet_cache:
            facet_cache.clear()
            time_items = [item for item in dataset_items
                          if creation_time_hit(item, time_filter.value, creation_filter_now['value'])]
            facet_count, facet_values = facet_counts(time_items, key[0], key[1])
            facet_dimensions = facet_dimension_counts(time_items, key[0], key[1])
            facet_cache[key] = (facet_count, facet_values, facet_dimensions)
        count, counters, dimension_counts = facet_cache[key]
        selected_count = sum(len(values) for values in applied_filters.values())
        excluded_count = sum(len(values) for values in applied_exclusions.values())
        matched_count = sum(filter_hit(item) for item in dataset_items)
        facet_summary.text = f'{matched_count} 个匹配数据集' + (
            f' / {count} 个当前层级数据集 · 命中 {selected_count} · 剔除 {excluded_count}'
            if selected_count or excluded_count else '')
        with facet_overview:
            for dimension, dimension_count in dimension_counts.items():
                title = schema['dimensions'].get(dimension, {}).get('label', dimension)
                with ui.row().classes('items-center gap-1 shrink-0'):
                    label(title, 'tiny soft')
                    label(str(dimension_count), 'tiny text-blue-700 bg-blue-50 rounded px-1')
            if not dimension_counts:
                label('暂无命中标签', 'tiny soft')
        with facet_holder:
            dimensions_to_show = dict(counters)
            for dimension in applied_filters.keys() | applied_exclusions.keys():
                dimensions_to_show.setdefault(dimension, Counter())
            if not dimensions_to_show:
                label('当前搜索结果尚无标签', 'tiny soft')
            for dimension, values in dimensions_to_show.items():
                selected_values = applied_filters.get(dimension, set()) | applied_exclusions.get(dimension, set())
                if not values and not selected_values:
                    continue
                title = schema['dimensions'].get(dimension, {}).get('label', dimension)
                with ui.column().classes('facet-dimension-card border rounded p-2 gap-1'):
                    label(f'{title} · {dimension_counts.get(dimension, 0)}',
                          'facet-dimension-title text-xs font-semibold')
                    with ui.column().classes('facet-option-list w-full gap-0'):
                        with ui.row().classes('facet-option-heading w-full items-center gap-0'):
                            label('或', 'facet-option-heading-cell').tooltip('命中：同维度任意勾选值')
                            label('×', 'facet-option-heading-cell').tooltip('剔除：不能包含此值')
                            label('枚举 · 数量', 'tiny soft')
                        controls = facet_controls.setdefault(dimension, [])
                        visible_values = values.most_common(50)
                        visible_names = {value for value, _ in visible_values}
                        visible_values.extend((value, values.get(value, 0)) for value in sorted(selected_values)
                                              if value not in visible_names)
                        for value, value_count in visible_values:
                            with ui.row().classes('facet-option-row w-full items-start gap-0 flex-nowrap'):
                                include = ui.checkbox(value=value in applied_filters.get(dimension, set())).props(
                                    'dense size=xs').classes('facet-option-toggle').tooltip(f'命中：{value}')
                                exclude = ui.checkbox(value=value in applied_exclusions.get(dimension, set())).props(
                                    'dense size=xs color=negative').classes('facet-option-toggle').tooltip(f'剔除：{value}')
                                label(f'{value} · {value_count}', 'facet-option-value').tooltip(value)
                            include.on_value_change(lambda event, other=exclude: other.set_value(False) if event.value else None)
                            exclude.on_value_change(lambda event, other=include: other.set_value(False) if event.value else None)
                            controls.append((value, include, exclude))
                        if len(values) > len(visible_values):
                            label(f'另有 {len(values) - len(visible_values):,} 个标签；可用上方搜索框查找',
                                  'tiny soft')

    def toggle_facets():
        expanded = not facet_details.visible
        facet_details.set_visibility(expanded)
        expand_button.text = '收起' if expanded else '展开'
        expand_button.props(f'icon={"expand_less" if expanded else "expand_more"}')

    def apply_facets():
        applied_filters.clear()
        applied_filters.update({dimension: {value for value, include, _ in controls if include.value}
                                for dimension, controls in facet_controls.items()
                                if any(include.value for _, include, _ in controls)})
        applied_exclusions.clear()
        applied_exclusions.update({dimension: {value for value, _, exclude in controls if exclude.value}
                                   for dimension, controls in facet_controls.items()
                                   if any(exclude.value for _, _, exclude in controls)})
        render_facets()
        if facet_details.visible:
            toggle_facets()
        return render_tree()

    def clear_facets():
        applied_filters.clear()
        applied_exclusions.clear()
        render_facets()
        return render_tree()

    def render_groups():
        group_holder.clear()
        groups = service.groups(uid)
        datasets_by_path = {item['path']: item for item in dataset_items}
        by_parent: dict[int | None, list[dict]] = {}
        for group in groups:
            by_parent.setdefault(group['parent_id'], []).append(group)

        def branch(parent_id: int | None, depth: int = 0):
            if depth > 12:
                return
            for group in by_parent.get(parent_id, []):
                with ui.expansion(group['name'], icon='folder_special').classes('w-full') as expansion:
                    member_holder = ui.column().classes('w-full gap-0')
                    member_more = ui.column().classes('w-full gap-0')

                    def append_members(offset: int = 0, current_group=group,
                                       target=member_holder, paging=member_more):
                        entries = current_group['items']
                        with target:
                            for entry in entries[offset:offset + 100]:
                                item = datasets_by_path.get(entry['path'])
                                if entry['item_kind'] == 'dataset' and item:
                                    with ui.row().classes(
                                            'tree-row dataset-tree-leaf items-center gap-1 relative') as member_row:
                                        path_target(member_row, item['path'])
                                        ui.button(icon='dataset', on_click=lambda d=item: show_dataset(d)).props(
                                            'flat dense round size=xs')
                                        dataset_label(item, lambda d=item: show_dataset(d))
                                else:
                                    with ui.row().classes('tree-row items-center') as member_row:
                                        path_target(member_row, entry['path'])
                                        ui.button(Path(entry['path']).name, icon='folder',
                                                  on_click=lambda p=entry['path']: show_directory(p)).props(
                                            'flat dense no-caps').classes('min-w-0 path-clip')
                        paging.clear()
                        if offset + 100 < len(entries):
                            with paging:
                                ui.button(f'加载更多（剩余 {len(entries) - offset - 100:,}）',
                                          on_click=lambda next_offset=offset + 100, action=append_members:
                                          action(next_offset)).props('flat dense no-caps')

                    loaded = {'value': False}

                    def load_members(_=None, action=append_members, state=loaded):
                        if not state['value']:
                            state['value'] = True
                            action()

                    expansion.on('show', load_members)
                    branch(group['id'], depth + 1)

        with group_holder:
            branch(None)
            if not groups:
                label('尚无 Group，可从右侧添加', 'tiny soft px-2 py-2')

    def render_dataset_tree():
        items = dataset_items
        visible_roots = {item['id']: item['root_id'] for item in items}
        tree_items = [dict(item, parent_id=item['parent_id']
                           if visible_roots.get(item['parent_id']) == item['root_id'] else None)
                      for item in items]
        by_parent: dict[int | None, list[dict]] = {}
        by_root: dict[int, list[dict]] = {}
        for item in tree_items:
            by_parent.setdefault(item['parent_id'], []).append(item)
            by_root.setdefault(item['root_id'], []).append(item)
        match_cache: dict[int, bool] = {}

        def matches(item: dict) -> bool:
            if item['id'] not in match_cache:
                match_cache[item['id']] = filter_hit(item) or any(
                    matches(child) for child in by_parent.get(item['id'], []))
            return match_cache[item['id']]

        filtering = bool((query.value or '').strip() or applied_filters or applied_exclusions
                         or time_filter.value != 'all')
        auto_limit = 80
        target_level = int(level_filter.value)
        target_hit_count, auto_visible_ids, auto_open_ids, auto_root_ids = (
            auto_expansion_paths(tree_items, target_level, filter_hit, auto_limit)
            if filtering else (0, set(), set(), set()))

        page_size = 80

        def append_children(parent_id: int | None, root_id: int, holder, more_holder,
                            offset: int = 0, *, unrestricted: bool = False):
            children = tree_children(by_parent, parent_id, root_id, matches,
                                     unrestricted=unrestricted)
            children.sort(key=lambda item: (item['id'] not in auto_visible_ids, item['path']))
            end = min(offset + page_size, len(children))
            with holder:
                for item in children[offset:end]:
                    descendants = bool(by_parent.get(item['id']))
                    if descendants:
                        auto_open = not unrestricted and item['id'] in auto_open_ids
                        with ui.expansion(icon='dataset' if item['level'] == 1 else 'topic',
                                          value=auto_open).classes('w-full dataset-tree-expansion') as expansion:
                            with expansion.add_slot('header'):
                                with ui.row().classes(
                                        'dataset-tree-header items-center min-w-0 w-full flex-nowrap') as node_header:
                                    path_target(node_header, item['path'], item['id'])
                                    dataset_label(item)
                                    ui.button(icon='visibility').props('flat round dense size=xs').classes(
                                        'dataset-tree-eye').on(
                                            'click', lambda _, d=item: show_dataset(d),
                                            js_handler='(event) => { event.stopPropagation(); emit(); }',
                                        )
                            child_holder = ui.column().classes('w-full gap-0')
                            child_more = ui.column().classes('w-full gap-0')
                            loaded = {'mode': 'filtered' if auto_open else None}

                            def load_branch(_=None, dataset_id=item['id'], selected_root=root_id,
                                            target=child_holder, paging=child_more, state=loaded):
                                if state['mode'] == 'all':
                                    return
                                target.clear()
                                paging.clear()
                                append_children(dataset_id, selected_root, target, paging,
                                                unrestricted=True)
                                state['mode'] = 'all'

                            if auto_open:
                                append_children(item['id'], root_id, child_holder, child_more)
                            expansion.on_value_change(
                                lambda event, action=load_branch: action() if event.value else None)
                    else:
                        with ui.row().classes(
                                'tree-row dataset-tree-leaf dataset-tree-node-leaf items-center gap-1 relative') as leaf_row:
                            path_target(leaf_row, item['path'], item['id'])
                            ui.icon('dataset' if item['level'] == 1 else 'topic', size='16px').classes('text-blue-600')
                            dataset_label(item, lambda d=item: show_dataset(d))
            more_holder.clear()
            if end < len(children):
                with more_holder:
                    ui.button(f'加载更多（剩余 {len(children) - end:,}）',
                              on_click=lambda: append_children(parent_id, root_id, holder, more_holder,
                                                               end, unrestricted=unrestricted)).props(
                        'flat dense no-caps')

        with tree_holder:
            for root in roots:
                top_items = [item for item in by_parent.get(None, []) if item['root_id'] == root['id']]
                visible_top_items = [item for item in top_items if matches(item)]
                root_open = len(roots) == 1 or root['id'] in auto_root_ids
                with ui.expansion(icon='storage',
                                  value=root_open).classes('w-full') as expansion:
                    with expansion.add_slot('header'):
                        with ui.row().classes('items-center min-w-0 w-full') as root_header:
                            path_target(root_header, root['path'])
                            root_label = label(Path(root['path']).name or root['path'], 'text-xs path-clip')
                            root_label.props['title'] = root['path']
                    root_holder = ui.column().classes('w-full gap-0')
                    root_more = ui.column().classes('w-full gap-0')
                    loaded = {'mode': 'filtered' if root_open else None}
                    if root_open:
                        append_children(None, root['id'], root_holder, root_more)

                    def load_root(selected_root=root['id'], target=root_holder,
                                  paging=root_more, state=loaded):
                        if state['mode'] == 'all':
                            return
                        target.clear()
                        paging.clear()
                        append_children(None, selected_root, target, paging, unrestricted=True)
                        state['mode'] = 'all'

                    expansion.on_value_change(
                        lambda event, action=load_root: action() if event.value else None)
                    if not by_root.get(root['id']):
                        label('此根目录尚无已注册数据集', 'tiny soft px-2 py-2')
                    elif not visible_top_items:
                        label('此根目录没有符合当前筛选条件的顶层数据集' if filtering else
                              '此根目录的已注册数据集缺少顶层节点，请检查扫描结果',
                              'tiny soft px-2 py-2')
            if not items:
                label('尚未注册数据集，请先运行扫描。', 'soft text-xs p-3')
        visible_count = sum(level_hit(item, level_filter.value) for item in items)
        tree_status.text = (f'{sum(filter_hit(item) for item in items)} 个匹配数据集 / '
                            f'{visible_count} 个当前层级数据集 / {len(items)} 个已注册数据集' +
                            (f' · 已自动展示前 {auto_limit} 个 L{target_level} 命中项，其余可手动展开'
                             if target_hit_count > auto_limit else
                             f' · 已自动展示 {target_hit_count} 个 L{target_level} 命中项'
                             if filtering and target_hit_count else ''))

    async def render_raw_tree(revision: int):
        needle = (query.value or '').strip()
        matched_by_root: dict[str, set[str] | None] = {}
        truncated = False
        if needle:
            tree_status.text = '正在搜索全部根目录…'
            results = await asyncio.gather(*(
                asyncio.to_thread(service.search_raw_tree, uid, root['path'], needle)
                for root in roots
            ), return_exceptions=True)
            if revision != render_revision or view.value != 'raw':
                return
            for root, result in zip(roots, results):
                if isinstance(result, Exception):
                    matched_by_root[root['path']] = set()
                    truncated = True
                else:
                    matched_by_root[root['path']] = None if needle.lower() in Path(root['path']).name.lower() else result['paths']
                    truncated |= result['truncated']
            count = sum(len(paths or ()) for paths in matched_by_root.values())
            tree_status.text = f'匹配路径及祖先 {count} 个' + (' · 搜索预算已用尽，结果可能不完整' if truncated else '')
        else:
            tree_status.text = '按需展开，每次加载 100 项'
            matched_by_root = {root['path']: None for root in roots}

        expanded_search_paths = set()
        for allowed in matched_by_root.values():
            if allowed:
                for candidate in allowed:
                    expanded_search_paths.update(str(parent) for parent in Path(candidate).parents)

        def directory_node(path: str, allowed_paths: set[str] | None, depth: int = 0, opened: bool = False):
            if depth > 30:
                return
            with ui.expansion(icon='folder' if depth else 'storage',
                              value=opened).classes('w-full raw-tree-expansion') as expansion:
                with expansion.add_slot('header'):
                    with ui.row().classes('dataset-tree-header items-center min-w-0 w-full flex-nowrap') as directory_header:
                        path_target(directory_header, path)
                        folder_name = label(Path(path).name or path, 'text-xs path-clip flex-1 min-w-0')
                        folder_name.props['title'] = path
                        ui.button(icon='visibility').props('flat round dense size=xs').classes(
                            'dataset-tree-eye').on(
                                'click', lambda _, p=path: show_directory(p),
                                js_handler='(event) => { event.stopPropagation(); emit(); }',
                            )
                children_holder = ui.column().classes('w-full gap-0')

            def load_page(offset: int, visible_paths: set[str] | None):
                try:
                    children = service.raw_children(uid, path, limit=101, offset=offset, allowed_paths=visible_paths)
                    with children_holder:
                        for child in children[:100]:
                            if child['kind'] == 'directory':
                                directory_node(
                                    child['path'], visible_paths, depth + 1,
                                    opened=visible_paths is not None and child['path'] in expanded_search_paths,
                                )
                            else:
                                with ui.row().classes(
                                        'tree-row dataset-tree-leaf items-center gap-1 relative') as file_row:
                                    path_target(file_row, child['path'])
                                    ui.icon('description', size='16px').classes('text-blue-600')
                                    file_button = ui.button(child['name'],
                                              on_click=lambda p=child['path']: show_file(p)).props(
                                        'flat dense no-caps').classes('min-w-0 path-clip')
                                    file_button.props['title'] = child['path']
                        if len(children) > 100:
                            more = ui.button('加载更多…').props('flat dense no-caps').classes('tree-row')
                            more.on_click(lambda: (more.delete(), load_page(offset + 100, visible_paths)))
                except Exception as exc:
                    with children_holder:
                        label(str(exc), 'text-red-600 text-xs')

            def load_children(_=None):
                if expansion.value:
                    children_holder.clear()
                    # A user-triggered expansion is for browsing the selected directory,
                    # so its direct children must no longer be restricted by the search path set.
                    load_page(0, None)

            expansion.on_value_change(load_children)
            if expansion.value:
                # Keep the initial search render focused on matches and their ancestors.
                load_page(0, allowed_paths)

        tree_holder.clear()
        with tree_holder:
            for root in roots:
                allowed = matched_by_root[root['path']]
                if needle and allowed is not None and not allowed:
                    continue
                directory_node(root['path'], allowed, opened=bool(needle) or len(roots) == 1)

    async def render_tree():
        nonlocal render_revision
        render_revision += 1
        revision = render_revision
        if view.value == 'lineage':
            return
        tree_holder.clear()
        tree_title.text = '数据集层级树' if view.value == 'dataset' else '原始目录树'
        if view.value == 'dataset':
            render_dataset_tree()
        else:
            await render_raw_tree(revision)

    def switch_name_language():
        render_groups()
        return render_tree()

    def update_chat_context():
        dataset_id = selected.get('dataset_id')
        item = next((entry for entry in dataset_items if entry['id'] == dataset_id), None)
        chat_context.text = (f"当前数据集：{item['name']} · L{item['level']}"
                             if item else '当前未选择数据集，将基于全部数据集回答。')

    def render_chat():
        chat_holder.clear()
        with chat_holder:
            if not chat_messages:
                with ui.column().classes('ai-chat-empty w-full gap-1'):
                    label('可以让我查找、比较数据集，或评价当前选中的数据集。', 'text-xs soft')
                    label('回答仅依据当前账号可见的目录、标签、简介和有界样本。', 'tiny soft')
            for message in chat_messages:
                sent = message['role'] == 'user'
                with ui.column().classes('ai-chat-message ' + ('ai-chat-user' if sent else 'ai-chat-assistant')):
                    label('你' if sent else '数阁 AI', 'tiny font-semibold')
                    label(message['content'], 'text-xs whitespace-pre-wrap')
        ui.run_javascript("""
            const boxes = document.querySelectorAll('.ai-chat-messages');
            const box = boxes[boxes.length - 1];
            if (box) box.scrollTop = box.scrollHeight;
        """)

    def toggle_chat():
        if view.value != 'dataset':
            return
        visible = not chat_panel.visible
        chat_panel.set_visibility(visible)
        if visible:
            update_chat_context()
            render_chat()

    def close_chat():
        chat_panel.set_visibility(False)

    def ask_preset(question: str):
        chat_input.value = question
        return send_chat()

    async def send_chat():
        question = str(chat_input.value or '').strip()
        if not question:
            return
        if not chat_group.value:
            ui.notify('请先在“配置”中创建并选择 Endpoint Group', type='warning')
            return
        history = list(chat_messages)
        chat_messages.append({'role': 'user', 'content': question})
        chat_input.value = ''
        chat_input.disable()
        send_button.disable()
        render_chat()
        try:
            answer = await asyncio.to_thread(
                service.chat_about_datasets, uid, int(chat_group.value), question,
                history, selected.get('dataset_id'))
            chat_messages.append({'role': 'assistant', 'content': answer})
        except Exception as exc:
            chat_messages.append({'role': 'assistant', 'content': f'请求失败：{exc}'})
        finally:
            chat_input.enable()
            send_button.enable()
            render_chat()

    async def switch_view():
        nonlocal lineage_ready
        selected.clear()
        in_lineage = view.value == 'lineage'
        splitter.set_visibility(not in_lineage)
        lineage_area.set_visibility(in_lineage)
        if in_lineage and not lineage_ready:
            with lineage_area:
                lineage_design_view(service, uid)
            lineage_ready = True
        query.set_visibility(not in_lineage)
        filter_area.set_visibility(view.value == 'dataset')
        name_language.set_visibility(view.value == 'dataset')
        ai_button.set_visibility(view.value == 'dataset')
        if view.value != 'dataset':
            close_chat()
        update_chat_context()
        if view.value == 'dataset':
            render_facets()
        if in_lineage:
            return
        detail_holder.clear()
        detail_nav.set_visibility(False)
        detail_holder.classes(remove='has-detail-nav')
        with detail_holder:
            label('内容显示区', 'section-title')
            label('从左侧选择目录、文件或数据集。', 'soft text-xs')
        await render_tree()

    render_groups()
    def search_changed():
        if view.value == 'dataset':
            render_facets()
        return render_tree()

    query.on_value_change(lambda _: search_changed())
    async def time_changed():
        if time_filter.value == 'all':
            time_status.text = ''
        else:
            time_filter.disable()
            time_status.text = '正在读取目录创建时间…'
            try:
                timestamps = await asyncio.to_thread(service.dataset_directory_creation_times, uid)
                for item in dataset_items:
                    item['_directory_created_at'] = timestamps.get(item['id'])
                unknown = sum(value is None for value in timestamps.values())
                time_status.text = (f'{unknown} 个目录未提供创建时间，近期筛选不包含它们；'
                                    '近1月按30天、近1年按365天计算。')
            except Exception as exc:
                time_status.text = ''
                ui.notify(f'读取目录创建时间失败：{exc}', type='negative')
                time_filter.value = 'all'
            finally:
                time_filter.enable()
        creation_filter_now['value'] = time.time()
        facet_cache.clear()
        if view.value == 'dataset':
            render_facets()
            await render_tree()

    time_filter.on_value_change(lambda _: time_changed())
    def level_changed():
        return search_changed()

    level_filter.on_value_change(lambda _: level_changed())
    name_language.on_value_change(lambda _: switch_name_language())
    view.on_value_change(lambda _: switch_view())
    send_button.on_click(send_chat)
    chat_input.on('keydown.enter', lambda event: send_chat()
                  if not getattr(event, 'args', {}).get('shiftKey') else None)
    if initial_view == 'dataset':
        with timed_stage('/directory', 'facets_render', uid):
            render_facets()
    ui.timer(0.05, render_tree, once=True)
    diagnostic_logger.info('页面构建完成 route=/directory user=%s datasets=%d elapsed_ms=%d',
                           uid, len(dataset_items), round((time.monotonic() - page_started) * 1000))


def dataset_exploration_placeholder_page(service: PlatformService):
    user, main = shell(service, '/datasets', '数据集探索', '此入口保留，供后续扩展。')
    if not user:
        return
    with main:
        with ui.column().classes('surface w-full max-w-3xl mt-6 p-7 gap-3'):
            ui.icon('account_tree', size='32px').classes('text-blue-600')
            label('数据集探索 · 待扩展', 'text-xl font-semibold')
            label('原有的数据集父子树、搜索与随机样本功能，现已合并至“目录探索”的“数据集层级”视角。', 'soft')
            ui.button('前往目录探索', icon='folder_open', on_click=lambda: ui.navigate.to('/directory', new_tab=True)).props('no-caps')
