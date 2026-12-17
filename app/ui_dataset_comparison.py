"""Standalone dataset comparison page."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from urllib.parse import quote

from nicegui import ui

from .exploration_logic import dataset_tags
from .quality_recognition import (PROPELLA_DIMENSION_LABELS, propella_chart_options,
                                  propella_dimension_explanations)
from .readers import sample_dataset
from .services import PlatformService
from .ui_common import format_bytes, label, shell
from .ui_dataset_profiles import content_chart_options, render_field_profile


SECTIONS = {'overview': '概况', 'content': '内容分布', 'quality': '质量'}
ASSETS = Path(__file__).with_name('static')


def _group_options(groups: list[dict], datasets: list[dict]) -> dict[str, tuple[str, list[int]]]:
    ids_by_path = {item['path']: item['id'] for item in datasets}
    options = {}
    for group in groups:
        members = list(dict.fromkeys(ids_by_path[item['path']] for item in group['items']
                                     if item['item_kind'] == 'dataset' and item['path'] in ids_by_path))
        options[f"group-{group['id']}"] = (f"Group · {group['name']} · {len(members)} 个数据集", members)
    return options


def _content_results(service: PlatformService, user_id: int, items: list[dict]):
    results, dimensions = {}, {}
    for item in items:
        result = service.content_result_overview(user_id, item['id'])
        results[item['id']] = result
        if not result or result['profile_version'] < 2:
            continue
        for offset in range(0, result['dimension_count'], 20):
            for dimension in service.content_dimensions_page(user_id, result['id'], offset=offset, limit=20):
                dimensions.setdefault(dimension['field_path'], {})[item['id']] = dimension
    return results, dimensions


def _render_overview(item: dict, key: str) -> None:
    if key == 'formats':
        formats = item.get('formats') or []
        if isinstance(formats, str):
            try:
                formats = json.loads(formats)
            except ValueError:
                formats = []
        label('、'.join(map(str, formats)) or '未记录', 'text-sm soft')
    elif key == 'tags':
        tags = [f'{dimension}：{" / ".join(map(str, values))}'
                for dimension, values in dataset_tags(item).items() if values]
        label('\n'.join(tags) or '未记录', 'text-sm soft whitespace-pre-wrap')
    else:
        label(item.get('description') or '尚无介绍', 'text-sm soft whitespace-pre-wrap')


def _render_content_summary(result: dict | None) -> None:
    if not result:
        label('尚无内容画像。', 'text-sm soft')
    elif result['profile_version'] < 2:
        label('当前是旧版字段画像，重新运行内容识别后可比较。', 'text-sm soft')
    else:
        bottom_k = result['sampling_method'] == 'bottom_k'
        method = 'Bottom-K' if bottom_k else '随机文件前缀'
        source_label = '实际扫描' if bottom_k else '估计来源'
        label(f"{method} · 抽样 {result['sample_size']:,} 条 · "
              f"{source_label} {result['scanned_records']:,} 条 · {result['file_count']} 个文件",
              'text-sm soft')
        label(f"字段 {result['field_count']} 个 · 维度 {result['dimension_count']} 个 · "
              f"生成于 {result['created_at']}", 'tiny soft')
        if result['dataset_updated_at'] != result['current_updated_at']:
            label('数据集索引已更新，建议重新识别。', 'tiny text-amber-700')


def _render_content_dimension(dimension: dict | None) -> None:
    if not dimension:
        label('未识别到该维度。', 'text-sm soft')
        return
    with ui.element('div').classes('compare-chart-heading w-full'):
        with ui.column().classes('compare-chart-heading-content w-full gap-1'):
            if dimension['display_name'] != dimension['field_path']:
                label(dimension['display_name'], 'text-sm font-medium')
            label(f"{dimension['role']} · {dimension['transform']} · 覆盖率 {dimension['coverage']:.1%} · "
                  f"不同值 {dimension['distinct_count']:,}", 'tiny soft')
    height = max(240, min(460, len(dimension['stats'].get('values') or []) * 22 + 80))
    ui.echart(content_chart_options(dimension)).classes('w-full').style(f'height: {height}px')
    if dimension['explanation']:
        label(dimension['explanation'], 'tiny soft')
    label(f"样本口径 · Top {dimension['stats'].get('top_k', 20)} · "
          f"SQL 来源 {dimension['stats'].get('sql_source', '—')}", 'tiny soft')


def _render_samples(service: PlatformService, user_id: int, dataset_id: int) -> None:
    with ui.row().classes('w-full items-center gap-2'):
        count = ui.select([8, 20, 100], value=8, label='条数').props('outlined dense').classes('w-20')
        button = ui.button('读取样本', icon='data_object').props('outline dense no-caps')
    output = ui.column().classes('w-full gap-2')

    def read(limit: int) -> dict:
        item = service.dataset(user_id, dataset_id)
        service.resolve_user_path(user_id, item['path'])
        return sample_dataset(item, limit)

    async def load() -> None:
        button.disable()
        output.clear()
        with output:
            label('正在读取样本…', 'tiny soft')
        try:
            result = await asyncio.to_thread(read, count.value)
            if output.is_deleted:
                return
            output.clear()
            with output:
                label(result['scope'], 'tiny soft break-words')
                for index, row in enumerate(result['records'], 1):
                    label(f"#{index} · {row['file']}", 'tiny soft break-all')
                    ui.code(json.dumps(row['record'], ensure_ascii=False, indent=2),
                            language='json').classes('w-full min-w-0')
                if not result['records']:
                    label('没有读到可展示的样本。', 'text-sm soft')
            button.set_text('重新抽样')
        except (OSError, TypeError, ValueError, RuntimeError) as exc:
            if not output.is_deleted:
                output.clear()
                with output:
                    label(str(exc), 'text-sm text-amber-700 break-words')
        finally:
            if not button.is_deleted:
                button.enable()

    button.on_click(load)


def _render_quality_summary(result: dict | None) -> None:
    if not result:
        label('尚无 LLM 识别质量结果。', 'text-sm soft')
        return
    kind = '子集汇总' if result['result_kind'] == 'aggregate' else '直接识别'
    label(f"{kind} · Endpoint Group #{result['endpoint_group_id']} · {result['updated_at']}", 'tiny soft')
    label(f"估计来源记录 {result['source_records']:,} · 抽样 {result['sample_size']:,} · "
          f"有效标注 {result['valid_annotations']:,} · 失败 {result['failed_annotations']:,}", 'text-sm soft')
    if kind == '子集汇总':
        label(f"已覆盖直接子集 {result['covered_children']:,}/{result['total_children']:,}",
              'tiny soft')
    if not result['stats'].get('counts'):
        label('该结果没有可展示的统计维度。', 'tiny soft')


def _render_quality_dimension(dimension: str, result: dict | None) -> None:
    values = (result['stats'].get('counts') or {}).get(dimension) if result else None
    if not values:
        label('未识别到该维度。', 'text-sm soft')
        return
    if explanation := propella_dimension_explanations().get(dimension):
        label(explanation, 'tiny soft')
    height = max(256, 80 + min(20, len(values)) * 34)
    ui.echart(propella_chart_options(dimension, values, show_title=False)).classes('w-full').style(
        f'height: {height}px')


def dataset_comparison_page(service: PlatformService) -> None:
    user, main = shell(service, '/comparison', '数据集对比', '并排比较数据集的概况、内容分布和质量。')
    if not user:
        return

    uid = user['id']
    datasets = service.datasets_for_exploration(uid)
    groups = _group_options(service.groups(uid), datasets)
    options = {key: title for key, (title, _) in groups.items()}
    options.update({item['id']: f"{item.get('name_zh') or item['name']} · L{item['level']} · {item['path']}"
                    for item in datasets})
    selected_ids: list[int] = []

    ui.add_css((ASSETS / 'dataset_comparison.css').read_text())
    ui.add_head_html('<script>' + (ASSETS / 'dataset_comparison.js').read_text() + '</script>')
    with main:
        with ui.column().classes('surface w-full p-4 mt-5 gap-2'):
            selector = ui.select(options, label='选择数据集（2–4 个）', multiple=True, value=[],
                                 with_input=True).props('outlined dense use-chips options-dense').classes('w-full')
            status = label('请选择至少 2 个数据集，或从列表顶部选择 Group。', 'tiny soft')
            with ui.row().classes('w-full items-center gap-3'):
                compare_button = ui.button('开始对比', icon='compare_arrows').props('color=primary no-caps')
                with ui.row().classes('items-center gap-3').props('role=group aria-label=对比内容'):
                    sections = {key: ui.checkbox(title, value=key == 'overview').props('dense')
                                for key, title in SECTIONS.items()}
        holder = ui.element('div').classes('dataset-comparison w-full mt-4')

    def add_group() -> None:
        values = selector.value or []
        members = [member for key in values if key in groups for member in groups[key][1]]
        ids = list(dict.fromkeys([value for value in values if isinstance(value, int)] + members))
        if ids != values:
            selector.set_value(ids)
        if len(ids) > 4:
            status.set_text(f'已选 {len(ids)} 个数据集，请保留最多 4 个后开始对比。')
        elif not ids and values:
            status.set_text('该 Group 没有可对比的已注册数据集。')
        elif len(ids) < 2:
            status.set_text('请选择至少 2 个数据集，或从列表顶部选择 Group。')
        else:
            status.set_text(f'已选 {len(ids)} 个数据集。')

    def render(*, reset: bool = False) -> None:
        if not selected_ids:
            return
        items = []
        for dataset_id in selected_ids:
            try:
                item = service.dataset(uid, dataset_id)
                if item['status'] == 'active':
                    items.append(item)
            except ValueError:
                continue
        holder.clear()
        active = [key for key, control in sections.items() if control.value]
        if len(items) < 2:
            status.set_text('至少需要 2 个可访问的已注册数据集。')
        elif not active:
            with holder:
                label('请选择要展示的对比内容。', 'text-sm soft')
        else:
            render_board(items, active)
        ui.run_javascript(f'window.mountDatasetComparison({holder.id}, {json.dumps(reset)})')

    def render_board(items: list[dict], active: list[str]) -> None:
        rows = []
        content, dimensions, quality = {}, {}, {}
        if 'overview' in active:
            rows.extend(('overview', key, title) for key, title in
                        (('formats', '文件格式'), ('tags', '标签'), ('description', '智能介绍')))
        if 'content' in active:
            content, dimensions = _content_results(service, uid, items)
            rows.append(('content', 'summary', '内容画像'))
            rows.extend(('content-dimension', key, key) for key in dimensions)
            rows.extend([('content', 'fields', '字段画像'), ('content', 'samples', '抽样样本')])
        if 'quality' in active:
            quality = {item['id']: service.propella_quality_result(uid, item['id']) for item in items}
            counts = dict.fromkeys(key for result in quality.values() if result
                                   for key, values in (result['stats'].get('counts') or {}).items() if values)
            rows.append(('quality', 'summary', '质量概况'))
            rows.extend(('quality-dimension', key, PROPELLA_DIMENSION_LABELS.get(key, key)) for key in counts)
            if any(result and result['stats'].get('description_examples') for result in quality.values()):
                rows.append(('quality', 'examples', '描述样例'))

        anchors = [(kind, key, title, quote(f'{kind}:{key}', safe='')) for kind, key, title in rows]
        with holder:
            with ui.element('nav').classes('compare-nav surface').props('aria-label=对比锚点'):
                label('对比目录', 'text-xs font-semibold mb-1')
                current_section = None
                for kind, _, title, anchor in anchors:
                    section = kind.removesuffix('-dimension')
                    if section != current_section:
                        label(SECTIONS[section], 'compare-nav-heading')
                        current_section = section
                    ui.button(title).props(f'flat dense no-caps data-compare-jump={anchor}').classes(
                        'compare-jump').tooltip(title)
            with ui.element('div').classes('compare-columns').style(f'--compare-count: {len(items)}'):
                for item in items:
                    dataset_id = item['id']
                    with ui.element('article').classes('compare-column surface').props(
                            f'data-compare-column={dataset_id}'):
                        with ui.column().classes('compare-header'):
                            name = item.get('name_zh') or item['name']
                            ui.link(name, f'/details/{dataset_id}', new_tab=True).classes(
                                'compare-name').tooltip(name)
                            label(f"L{item['level']} · {format_bytes(item['total_bytes'])} · "
                                  f"{item['file_count']:,} 文件", 'tiny soft')
                            label(item['path'], 'compare-path tiny mono soft').tooltip(item['path'])
                            ui.html('<label class="compare-link"><input type="checkbox" checked>联动滚动</label>')
                        with ui.element('div').classes('compare-scroll').props('tabindex=0'):
                            for kind, key, title, anchor in anchors:
                                with ui.element('section').classes('compare-row').props(
                                        f'data-compare-anchor={anchor}'):
                                    with ui.column().classes('compare-row-body'):
                                        label(title, 'compare-row-title text-sm font-semibold')
                                        if kind == 'overview':
                                            _render_overview(item, key)
                                        elif kind == 'content-dimension':
                                            _render_content_dimension(dimensions[key].get(dataset_id))
                                        elif kind == 'content' and key == 'summary':
                                            _render_content_summary(content[dataset_id])
                                        elif kind == 'content' and key == 'fields':
                                            result = content[dataset_id]
                                            fields = service.content_field_profile(uid, result['id']) if (
                                                result and result['profile_version'] >= 2) else []
                                            if fields:
                                                render_field_profile(fields)
                                            else:
                                                label('尚无字段画像。', 'text-sm soft')
                                        elif kind == 'content':
                                            _render_samples(service, uid, dataset_id)
                                        elif kind == 'quality-dimension':
                                            _render_quality_dimension(key, quality[dataset_id])
                                        elif key == 'summary':
                                            _render_quality_summary(quality[dataset_id])
                                        else:
                                            result = quality[dataset_id]
                                            examples = result['stats'].get('description_examples') if result else []
                                            if not examples:
                                                label('暂无描述样例。', 'text-sm soft')
                                            for example in examples or []:
                                                label(str(example), 'text-sm soft')
                            ui.element('div').classes('compare-scroll-spacer').props('aria-hidden=true')

    def compare() -> None:
        ids = [value for value in (selector.value or []) if isinstance(value, int)]
        if not 2 <= len(ids) <= 4:
            ui.notify('请选择 2–4 个数据集后再对比。', type='warning')
            return
        reset = ids != selected_ids
        selected_ids[:] = ids
        status.set_text(f'正在对比 {len(ids)} 个数据集。')
        render(reset=reset)

    selector.on_value_change(add_group)
    compare_button.on_click(compare)
    for control in sections.values():
        control.on_value_change(lambda: render())
