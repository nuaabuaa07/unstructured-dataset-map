from __future__ import annotations

import asyncio
import json
import time

from nicegui import app, ui

from .dashboard_charts import dashboard_chart_options
from .dataset_filters import facet_explorer_url
from .dataset_overview import (JSONL_EQUIVALENT_FACTORS, OTHER_LABEL,
                               TAG_CONFIDENCE_THRESHOLD, jsonl_equivalent_bytes,
                               tag_distribution)
from .metadata import read_readme
from .readers import sample_dataset
from .quality_recognition import (PROPELLA_DIMENSION_LABELS, propella_chart_options,
                                  propella_dimension_explanations)
from .services import PlatformService
from .diagnostics import logger as diagnostic_logger, timed_stage
from .ui_common import format_bytes, has_management_access, label, shell
from .ui_dataset_profiles import content_chart_options, render_field_profile


TAG_LABELS = {
    'task_type': '任务类型', 'source_organization': '来源出处', 'dataset_series': '数据系列',
    'domain': '领域', 'topic': '主题', 'discipline': '学科', 'genre': '文体',
    'training_stage': '训练阶段', 'language': '语言', 'file_format': '文件格式',
    'content_form': '内容形态', 'license': '许可证', 'modality': '模态类别',
    'data_structure': '数据结构', 'sample_granularity': '样本粒度',
    'generation_method': '生成方式', 'series': '数据系列（旧）', 'data_format': '数据格式（旧）',
}


def _notify_error(exc: Exception):
    ui.notify(str(exc), type='negative', timeout=6000)


def _formatted_json(raw: str | None) -> str:
    if not raw:
        return '{}'
    try:
        return json.dumps(json.loads(raw), ensure_ascii=False, indent=2)
    except (TypeError, ValueError):
        return str(raw)


def dataset_detail_page(service: PlatformService, dataset_id: int | None,
                        initial_tab: str | None = None):
    user, main = shell(service, '/details/current', '数据集详情', '查看数据集介绍、README、标签、识别记录与样本。')
    if not user:
        return
    if dataset_id is None:
        with main:
            with ui.column().classes('surface w-full max-w-[1200px] p-6 mt-7 gap-3'):
                label('请先从数据集列表选择一个数据集', 'section-title')
                ui.button('前往数据集列表', icon='arrow_forward',
                          on_click=lambda: ui.navigate.to('/details', new_tab=True)).props('outline no-caps')
        return
    user_id = user['id']
    page_started = time.monotonic()
    try:
        with timed_stage('/details/current', 'dataset_lookup', user_id):
            dataset = service.dataset(user_id, dataset_id)
    except ValueError:
        with main:
            with ui.column().classes('surface w-full max-w-[1200px] p-6 mt-7 gap-3'):
                label('数据集不存在或无权访问', 'section-title')
                ui.button('返回数据集列表', icon='arrow_back',
                          on_click=lambda: ui.navigate.to('/details', new_tab=True)).props('outline no-caps')
        return
    app.storage.user['last_dataset_id'] = dataset['id']
    try:
        metadata_details = json.loads(dataset.get('metadata_details_json') or '{}')
    except (TypeError, ValueError):
        metadata_details = {}
    if not isinstance(metadata_details, dict):
        metadata_details = {}
    with timed_stage('/details/current', 'endpoint_groups', user_id):
        propella_group = service.preferred_propella_group(user_id)
        content_group = next((group for group in service.endpoint_groups(user_id)
                              if group['endpoints']), None)
    chinese_name = (dataset.get('name_zh') or '').strip()
    with main, ui.column().classes('surface w-full max-w-[1200px] mt-7 gap-0 overflow-hidden'):
        with ui.row().classes('w-full items-start justify-between p-5 border-b border-slate-100'):
            with ui.column().classes('gap-0 min-w-0'):
                label(chinese_name or dataset['name'], 'text-xl font-bold')
                if chinese_name and chinese_name != dataset['name']:
                    label(dataset['name'], 'text-sm soft')
                label(dataset['path'], 'mono soft path-clip')
                label(f"层级 {dataset['level']} · {format_bytes(dataset['total_bytes'])} · {dataset['file_count']} 文件", 'tiny soft mt-2')
            with ui.row().classes('items-center gap-1'):
                ui.button('返回列表', icon='arrow_back', on_click=lambda: ui.navigate.to('/details', new_tab=True)).props('flat no-caps')
                favorite = ui.button(icon='star' if service.is_favorite(user_id, dataset_id) else 'star_border').props('flat round color=amber')

                def toggle_favorite():
                    active = service.toggle_favorite(user_id, dataset_id)
                    favorite.props(f"icon={'star' if active else 'star_border'}")
                    ui.notify('已收藏' if active else '已取消收藏')

                favorite.on_click(toggle_favorite)
        with ui.tabs().classes('w-full') as tabs:
            overview = ui.tab('智能介绍')
            readme_tab = ui.tab('README')
            tags_tab = ui.tab('标签')
            history_tab = ui.tab('识别记录')
            samples_tab = ui.tab('内容/样本')
            quality_tab = ui.tab('质量')
        with ui.tab_panels(tabs, value=quality_tab if initial_tab == 'quality' else overview).classes(
                'w-full min-h-[420px]'):
            with ui.tab_panel(overview):
                ui.markdown(dataset['description'] or '尚无智能介绍；可在“数据集识别 → 元数据生成”中配置 Group 后触发识别。').classes(
                    'dataset-markdown w-full text-sm')
                sources = metadata_details.get('web_sources') or []
                if isinstance(sources, list) and sources:
                    label('补充参考的公开资料', 'text-sm font-semibold mt-4')
                    for source in sources:
                        if isinstance(source, dict) and str(source.get('url') or '').startswith('https://'):
                            ui.link(str(source.get('title') or source['url']), source['url'], new_tab=True).classes('text-sm')
                label(f"来源：{dataset['metadata_source'] or '待识别'}", 'tiny soft mt-3')
                if has_management_access():
                    ui.button('生成 / 更新介绍与标签', icon='auto_awesome', on_click=lambda: _queue_one()).props('outline no-caps').classes('mt-3')
            with ui.tab_panel(readme_tab):
                with timed_stage('/details/current', 'readme', user_id):
                    content = read_readme(dataset, service.db, service.config)
                ui.code(content or '未找到 README.md', language='markdown').classes('w-full')
            with ui.tab_panel(tags_tab):
                tags = json.loads(dataset['tags_json'] or '{}')
                details = metadata_details.get('tag_details') or {}
                if not isinstance(details, dict):
                    details = {}
                if metadata_details.get('schema_version'):
                    label(f"标签体系 {metadata_details['schema_version']} · 提示词 {metadata_details.get('prompt_version', '—')} · "
                          f"模型 {metadata_details.get('model_name', '—')}", 'tiny soft mb-2')
                if not any(tags.values()):
                    label('尚无标签', 'soft')
                for dimension, values in tags.items():
                    if values:
                        with ui.column().classes('w-full gap-1 border-b border-slate-100 py-2'):
                            label(TAG_LABELS.get(dimension, dimension), 'tiny soft font-semibold')
                            for value in values:
                                entries = details.get(dimension, [])
                                detail = next((item for item in entries
                                               if isinstance(item, dict) and item.get('value') == value), None) if isinstance(entries, list) else None
                                with ui.row().classes('items-center gap-2'):
                                    label(str(value), 'pill')
                                    if detail:
                                        try:
                                            confidence = float(detail.get('confidence', 0))
                                        except (TypeError, ValueError):
                                            confidence = 0.0
                                        label(f'可信度 {confidence:.0%}', 'tiny soft')
                                        if detail.get('inherited'):
                                            label('继承自父级', 'pill warn-pill')
                                if detail:
                                    label('依据：' + '；'.join(detail.get('evidence') or []) +
                                          ' · 来源：' + ', '.join(detail.get('sources') or []),
                                          'tiny soft pl-2')
                                    if detail.get('inherited_from'):
                                        label('继承路径：' + detail['inherited_from'], 'tiny soft mono pl-2')
            with ui.tab_panel(history_tab):
                with timed_stage('/details/current', 'recognition_history', user_id):
                    runs = service.db.all('''SELECT id,generated_at,schema_version,prompt_version,model_name,
                                         endpoint_group_id,metadata_input_hash,final_result_json
                                         FROM metadata_runs WHERE user_id=? AND dataset_id=?
                                         ORDER BY id DESC LIMIT 20''', (user_id, dataset_id))
                    snapshots = service.db.all('''SELECT id,created_at,description,tags_json FROM metadata_snapshots
                                              WHERE user_id=? AND dataset_id=? ORDER BY id DESC LIMIT 20''',
                                           (user_id, dataset_id))
                if not runs and not snapshots:
                    label('暂无识别记录', 'soft')
                for run in runs:
                    with ui.expansion(f"{run['generated_at']} · {run['model_name']} · 标签体系 {run['schema_version']}"):
                        label(f"提示词版本 {run['prompt_version']} · Group {run['endpoint_group_id'] or '旧配置'} · "
                              f"输入哈希 {run['metadata_input_hash']}", 'tiny soft')
                        ui.code(_formatted_json(run['final_result_json']), language='json').classes('w-full')
                if snapshots:
                    label('刷新前保留的快照', 'text-sm font-semibold mt-3')
                    for snapshot in snapshots:
                        with ui.expansion(f"{snapshot['created_at']} · 快照 #{snapshot['id']}"):
                            ui.markdown(snapshot['description']).classes('dataset-markdown w-full text-sm')
                            ui.code(_formatted_json(snapshot['tags_json']), language='json').classes('w-full')
            with ui.tab_panel(samples_tab):
                with ui.row().classes('w-full items-start gap-3 flex-nowrap'):
                    with ui.column().classes('sticky top-4 self-start surface p-1 gap-0 z-10'):
                        for title, target, icon in (
                            ('内容画像', 'content-profile', 'analytics'),
                            ('字段画像', 'content-fields', 'table_chart'),
                            ('抽样样本', 'content-samples', 'data_object'),
                        ):
                            ui.button(icon=icon, on_click=lambda t=target: ui.run_javascript(
                                f"document.getElementById('{t}')?.scrollIntoView({{behavior:'smooth',block:'nearest'}})"
                            )).props('flat round dense').tooltip(title)
                    with ui.column().classes('flex-1 min-w-0 gap-4'):
                        with ui.column().classes('surface w-full p-4 gap-2').props('id=content-profile'):
                            with ui.row().classes('w-full items-center justify-between'):
                                label('字段维度分布', 'section-title')
                                if has_management_access():
                                    submit_content_button = ui.button(
                                        '一键提交内容识别', icon='rocket_launch',
                                        on_click=lambda: _queue_content()).props('outline dense no-caps')
                                    if not content_group:
                                        submit_content_button.disable()
                                ui.button('前往内容识别', icon='open_in_new', on_click=lambda:
                                          ui.navigate.to('/content-recognition', new_tab=True)).props(
                                              'flat dense no-caps')
                            profile_status = label('打开此页签后加载画像结果。', 'tiny soft')
                            charts_holder = ui.element('div').classes(
                                'grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-3 w-full')
                            more_button = ui.button('加载更多维度', icon='expand_more').props(
                                'outline dense no-caps')
                            more_button.set_visibility(False)
                        with ui.expansion('字段画像', icon='table_chart').classes('surface w-full p-2').props(
                                'id=content-fields') as fields_expansion:
                            fields_holder = ui.column().classes('w-full gap-1')
                            label('展开后读取字段画像。', 'tiny soft')
                        with ui.column().classes('surface w-full p-4 gap-3').props('id=content-samples'):
                            label('抽样样本', 'section-title')
                            with ui.row().classes('items-end gap-3'):
                                count = ui.select([8, 20, 100], value=8, label='抽样条数').props(
                                    'dense outlined').classes('w-32')
                                refresh_button = ui.button('重新抽样', icon='shuffle').props('outline no-caps')
                            result_holder = ui.column().classes('w-full gap-2 mt-3')

                content_state = {'loaded': False, 'result_id': None, 'offset': 0,
                                 'dimension_count': 0, 'fields_loaded': False,
                                 'samples_loaded': False}

                def load_more_dimensions() -> None:
                    result_id = content_state['result_id']
                    if result_id is None:
                        return
                    rows = service.content_dimensions_page(user_id, result_id,
                                                           offset=content_state['offset'], limit=6)
                    with charts_holder:
                        for dimension in rows:
                            with ui.column().classes('surface w-full min-w-0 p-3 gap-1'):
                                label(dimension['display_name'], 'text-sm font-semibold')
                                label(f"{dimension['field_path']} · {dimension['role']} · "
                                      f"{dimension['transform']} · 覆盖率 {dimension['coverage']:.1%} · "
                                      f"不同值 {dimension['distinct_count']:,}", 'tiny soft mono')
                                if dimension['explanation']:
                                    label(dimension['explanation'], 'tiny soft')
                                ui.echart(content_chart_options(dimension)).classes('w-full').style(
                                    f"height: {max(240, min(460, len(dimension['stats'].get('values') or []) * 22 + 80))}px")
                                label(f"样本口径 · Top {dimension['stats'].get('top_k', 20)} · "
                                      f"SQL 来源 {dimension['stats'].get('sql_source', '—')}", 'tiny soft')
                    content_state['offset'] += len(rows)
                    more_button.set_visibility(content_state['offset'] < content_state['dimension_count'])

                more_button.on_click(load_more_dimensions)

                def load_content() -> None:
                    if content_state['loaded']:
                        return
                    content_state['loaded'] = True
                    result = service.content_result_overview(user_id, dataset_id)
                    if not result:
                        profile_status.set_text('尚无内容画像。请在“运维管理 → 内容识别”提交任务。')
                        return
                    if result.get('profile_version', 1) < 2:
                        profile_status.set_text('当前是旧版字段画像，可能把问答正文误判为维度。请在“内容识别”重新运行；默认跳过设置会自动允许旧结果重算。')
                        return
                    content_state['result_id'] = result['id']
                    content_state['dimension_count'] = result['dimension_count']
                    stale = ' · 数据集索引已更新，建议重新识别' if result['dataset_updated_at'] != result['current_updated_at'] else ''
                    method_name = ('子级内容画像汇总' if result['aggregate'] else
                                   'Bottom-K' if result['sampling_method'] == 'bottom_k' else '随机文件前缀')
                    source_label = '子级累计扫描' if result['aggregate'] else (
                        '实际扫描' if result['sampling_method'] == 'bottom_k' else '估计来源')
                    coverage_note = (f" · 已覆盖子数据集 {result['covered_children']:,}/"
                                     f"{result['total_children']:,} · 图表合并子级抽样 Top 20"
                                     if result['aggregate'] else '')
                    profile_status.set_text(
                        f"{method_name} · 抽样 {result['sample_size']:,} 条 · "
                        f"{source_label} {result['scanned_records']:,} 条 · 涉及 {result['file_count']} 个文件 · "
                        f"字段 {result['field_count']} 个 · 维度 {result['dimension_count']} 个 · "
                        f"生成于 {result['created_at']}{coverage_note}{stale}")
                    if not result['dimension_count']:
                        with charts_holder:
                            label('样本中没有适合聚合的维度字段，可展开“字段画像”查看分类。', 'soft')
                    load_more_dimensions()

                def load_fields() -> None:
                    if content_state['fields_loaded'] or not content_state['result_id']:
                        return
                    content_state['fields_loaded'] = True
                    fields_holder.clear()
                    fields = service.content_field_profile(user_id, content_state['result_id'])
                    with fields_holder:
                        label('从最多 100 条随机记录发现字段，再用 DuckDB 对本次全部抽样记录统计空值与不同值。'
                              '空值包含字段缺失、null、空字符串和纯空格。', 'tiny soft')
                        render_field_profile(fields)

                fields_expansion.on('update:model-value', lambda event: load_fields() if event.args else None)
                samples_tab.on('click', lambda _: load_content())

                async def load_samples():
                    result_holder.clear()
                    with result_holder:
                        label('正在按需读取样本…', 'soft')
                    try:
                        result = await asyncio.to_thread(sample_dataset, dataset, int(count.value))
                        result_holder.clear()
                        with result_holder:
                            label(result['scope'], 'tiny soft')
                            for index, item in enumerate(result['records'], 1):
                                with ui.column().classes('record-card gap-1'):
                                    label(f"#{index} · {item['file']}", 'tiny soft')
                                    ui.code(json.dumps(item['record'], ensure_ascii=False, indent=2), language='json').classes('w-full')
                            if not result['records']:
                                label('没有读到可展示的样本', 'soft')
                    except Exception as exc:
                        _notify_error(exc)

                refresh_button.on_click(load_samples)

                async def load_samples_once() -> None:
                    if not content_state['samples_loaded']:
                        content_state['samples_loaded'] = True
                        await load_samples()

                samples_tab.on('click', lambda _: load_samples_once())
            with ui.tab_panel(quality_tab):
                with ui.row().classes('w-full items-center justify-between gap-3 flex-wrap'):
                    with ui.column().classes('gap-0'):
                        label('LLM识别质量', 'text-lg font-semibold')
                        if propella_group:
                            label(f"一键识别使用 Endpoint Group #{propella_group['id']}", 'tiny soft')
                        else:
                            label('尚未找到唯一可用的质量识别 Endpoint Group，请先在质量识别页选择或配置。',
                                  'tiny text-amber-700')
                    submit_propella_button = None
                    if has_management_access():
                        submit_propella_button = ui.button(
                            '一键提交 LLM识别质量', icon='rocket_launch',
                            on_click=lambda: _queue_propella(),
                        ).props('color=primary no-caps').tooltip('优先处理该数据集；已运行的任务继续执行')
                        if not propella_group:
                            submit_propella_button.disable()
                result = service.propella_quality_result(user_id, dataset_id)
                if not result:
                    label('尚无 LLM识别质量结果。可前往“运维管理 → 质量识别”创建任务。',
                          'soft mt-3')
                    if has_management_access():
                        ui.button('前往质量识别', icon='arrow_forward', on_click=lambda: ui.navigate.to(
                            '/quality-recognition', new_tab=True)).props('outline no-caps').classes('mt-3')
                else:
                    kind = '子集汇总' if result['result_kind'] == 'aggregate' else '直接识别'
                    label(f"{kind} · Endpoint Group #{result['endpoint_group_id']} · "
                          f"更新时间 {result['updated_at']}", 'tiny soft mt-1')
                    label(f"估计来源记录 {result['source_records']:,} · 抽样 {result['sample_size']:,} · "
                          f"有效标注 {result['valid_annotations']:,} · "
                          f"失败 {result['failed_annotations']:,}", 'text-sm mt-3')
                    if result['result_kind'] == 'aggregate':
                        label(f"已覆盖直接子集 {result['covered_children']:,}/"
                              f"{result['total_children']:,}；统计值按子集有效标注数汇总。",
                              'tiny soft')
                    elif result.get('asset_path'):
                        label('模型标注资产已保存。', 'tiny soft')
                    counts = result['stats'].get('counts') or {}
                    if not counts:
                        label('该结果没有可展示的统计维度。', 'soft mt-4')
                    else:
                        dimension_explanations = propella_dimension_explanations()
                        with ui.element('div').classes(
                                'w-full grid grid-cols-1 lg:grid-cols-2 gap-3 mt-4'):
                            for dimension, values in counts.items():
                                if not values:
                                    continue
                                with ui.column().classes('surface w-full p-2 gap-0'):
                                    with ui.row().classes('items-center gap-1 px-1 pt-1'):
                                        label(PROPELLA_DIMENSION_LABELS.get(dimension, dimension),
                                              'text-sm font-semibold')
                                        ui.icon('info_outline').classes(
                                            'text-slate-400 text-base cursor-help').tooltip(
                                                dimension_explanations.get(
                                                    dimension, '该维度暂无说明。')).classes(
                                                        'max-w-xs whitespace-normal')
                                    chart_height = max(256, 80 + min(20, len(values)) * 34)
                                    ui.echart(propella_chart_options(
                                        dimension, values, show_title=False)).classes(
                                        'w-full').style(f'height: {chart_height}px')
                    examples = result['stats'].get('description_examples') or []
                    if examples:
                        with ui.expansion('描述样例', icon='notes').classes('w-full mt-4'):
                            for example in examples:
                                label(str(example), 'text-sm border-b border-slate-100 py-1')

        def _queue_one():
            if not has_management_access():
                raise PermissionError('仅管理员可更新共享元信息')
            try:
                count = service.enqueue_metadata(user_id, [dataset_id], force=True, keep_snapshot=True,
                                                 management_access=has_management_access())
                ui.notify(f'已加入 {count} 个元信息任务；完成后刷新页面查看')
            except Exception as exc:
                _notify_error(exc)

        def _queue_propella():
            if not has_management_access():
                raise PermissionError('仅管理员可更新共享质量结果')
            try:
                group = service.preferred_propella_group(user_id)
                if not group:
                    raise ValueError('未找到唯一可用的质量识别 Endpoint Group，请先前往质量识别页选择或配置')
                report = service.enqueue_propella_quality(
                    user_id, int(group['id']), [dataset_id],
                    skip_recognized=False, front=True,
                    management_access=has_management_access())
                if report['queued']:
                    service.dispatch_quality_jobs()
                    submit_propella_button.disable()
                    ui.notify(f"已将 {report['queued']:,} 个叶子数据集加入 LLM识别质量队列；"
                              f"后台已开始执行。完成后刷新本页查看结果。", type='positive')
                else:
                    ui.notify(f"没有新增任务：已有 {report['skipped_active']:,} 个任务正在执行。")
            except Exception as exc:
                _notify_error(exc)

        def _queue_content():
            if not has_management_access():
                raise PermissionError('仅管理员可提交内容识别')
            try:
                group = content_group
                if not group:
                    raise ValueError('没有可用的内容识别 Endpoint Group，请先完成配置')
                report = service.enqueue_content_recognition(
                    user_id, int(group['id']), [dataset_id], skip_recognized=False,
                    front=True, management_access=has_management_access())
                if report['queued']:
                    service.dispatch_content_jobs()
                    submit_content_button.disable()
                    ui.notify('内容识别任务已优先入队；当前运行中的任务会继续执行。', type='positive')
                else:
                    ui.notify('该数据集已有未结束的内容识别任务。')
            except Exception as exc:
                _notify_error(exc)

    diagnostic_logger.info('页面构建完成 route=/details/current user=%s elapsed_ms=%d',
                           user_id, round((time.monotonic() - page_started) * 1000))

def dashboard_page(service: PlatformService):
    user, main = shell(service, '/dashboard', '数据总览', '按数据集层级查看规模与标签分布。')
    if not user:
        return
    user_id = user['id']
    all_datasets = service.datasets_for_dashboard(user_id)
    dimension_domains = (
        ('数据属性', ('modality', 'language', 'training_stage', 'task_type',
                  'source_organization', 'dataset_series', 'file_format')),
        ('内容主题', ('genre', 'discipline', 'domain', 'topic')),
    )
    def render_dashboard():
        dashboard_holder.clear()
        level = int(level_toggle.value)
        datasets = [item for item in all_datasets if item['level'] == level]
        distribution_datasets = []
        for item in datasets:
            prepared = dict(item)
            for field, fallback in (('tags_json', {}), ('metadata_details_json', {}),
                                    ('format_bytes_json', {}), ('formats', [])):
                try:
                    prepared[field] = json.loads(item.get(field) or json.dumps(fallback))
                except (TypeError, ValueError):
                    prepared[field] = fallback
            prepared['_jsonl_equivalent_bytes'] = jsonl_equivalent_bytes(prepared)
            distribution_datasets.append(prepared)
        stats = service.dashboard(user_id, level)
        mode = preview_mode.value
        share_key = 'count_share' if mode == 'count' else 'size_share'
        size_note = '；L4 封顶层级可能包含嵌套目录' if level == 4 else ''
        with dashboard_holder:
            with ui.element('div').classes('stat-grid w-full mt-4'):
                for title, value, hint, icon in (
                    ('已覆盖数据集', f"{stats['dataset_count']:,}", f'当前 L{level} 数据集', 'dataset'),
                    ('存储占用', format_bytes(stats['total_bytes']), f'当前 L{level} 目录原始大小合计{size_note}', 'hard_drive'),
                    ('文件总数', f"{stats['file_count']:,}", f'当前 L{level} 目录文件数合计{size_note}', 'description'),
                ):
                    with ui.column().classes('surface stat-card gap-1'):
                        with ui.row().classes('w-full justify-between items-center'):
                            label(title, 'soft text-xs')
                            ui.icon(icon).classes('text-blue-600')
                        label(value, 'stat-value')
                        label(hint, 'tiny soft')
                        if title == '已覆盖数据集':
                            with ui.row().classes('w-full gap-x-3 gap-y-1 mt-1 flex-wrap'):
                                for current in range(1, 5):
                                    classes = ('tiny font-semibold text-blue-700' if current == level
                                               else 'tiny soft')
                                    label(f"L{current} {stats['by_level'][current]:,}", classes)
            with ui.column().classes('w-full gap-1 mt-6'):
                with ui.row().classes('items-center gap-1'):
                    label('数据集预览', 'text-lg font-semibold')
                    with ui.button(icon='help_outline').props('flat round dense size=sm color=primary'):
                        with ui.menu().classes('max-w-[min(420px,92vw)] p-4'):
                            with ui.column().classes('gap-2'):
                                label('标签命中与加权口径', 'text-sm font-semibold')
                                label(f'命中阈值：置信度 ≥ {TAG_CONFIDENCE_THRESHOLD:.2f}。'
                                      '未达到阈值或没有有效置信度的标签不参与统计；若没有合格标签，'
                                      '该数据集全部计入“其他”。', 'text-xs')
                                label('同一维度命中多个标签时，先将合格标签的置信度相加，'
                                      '每个标签的权重 = 该标签置信度 ÷ 合格标签置信度之和。'
                                      '例如两项置信度为 0.9 和 0.6，则分别计 0.6 个、0.4 个数据集。', 'text-xs')
                                label('每个标签分得的数据大小 = 该数据集的 JSONL 等价大小 × 权重；'
                                      '个数占比以当前层级数据集总数为分母，大小占比以当前层级 JSONL 等价总大小为分母。'
                                      '扫描确认的文件格式按置信度 1.0 计算；总大小为 0 时大小占比回退为个数占比。', 'text-xs')
                label((f'当前为 L{level}：每个百分比以这一层级的全部数据集为分母。'
                       if mode == 'count' else
                       f'当前为 L{level}：每个百分比以这一层级的 JSONL 等价总大小为分母。') +
                      '合格标签按置信度切分；未命中归入“其他”。完整列表占比合计 100%。'
                      '点击标签可查看全部命中数据集。', 'tiny soft')
                if mode == 'size':
                    factors = '，'.join(f'{name}×{factor:g}' for name, factor in JSONL_EQUIVALENT_FACTORS.items())
                    label(f'JSONL 等价换算系数：{factors}；属于容量估算。', 'tiny soft')
            for domain_title, dimensions in dimension_domains:
                with ui.row().classes('w-full items-center gap-3 mt-6 mb-2'):
                    ui.element('div').classes('w-1 h-6 rounded bg-blue-600')
                    label(domain_title, 'text-base font-semibold')
                with ui.element('div').classes('chart-grid w-full'):
                    for dimension in dimensions:
                        values = tag_distribution(distribution_datasets, dimension)
                        metric = 'count' if mode == 'count' else 'size'
                        values.sort(key=lambda item: (-item[metric], item['name']))
                        with ui.column().classes('surface chart-box gap-2 min-w-0'):
                            label(TAG_LABELS[dimension], 'section-title')
                            label('置信度加权 · 个数' if mode == 'count' else '置信度加权 · JSONL 等价大小', 'tiny soft')
                            if not values:
                                label('当前层级暂无此维度的标签', 'empty-box w-full')
                                continue
                            ui.echart(dashboard_chart_options(dimension, values, mode)).classes('w-full h-64')
                            if len(values) > 8:
                                label(f'图中显示前 7 项与其余标签汇总；下方列出全部 {len(values)} 项', 'tiny soft')
                            values_holder = ui.column().classes('w-full gap-0 max-h-56 overflow-y-auto')
                            more_values = ui.row().classes('w-full justify-center')

                            def append_values(start: int, current_values=values, target=values_holder,
                                              paging=more_values, current_mode=mode,
                                              current_share_key=share_key, dimension_name=dimension):
                                with target:
                                    for item in current_values[start:start + 20]:
                                        share = item[current_share_key]
                                        if current_mode == 'count':
                                            amount = f"{item['count']:.3f}".rstrip('0').rstrip('.') + ' 个'
                                        else:
                                            amount = ('约 ' + (f"{item['size']:.1f} B" if item['size'] < 1024
                                                             else format_bytes(item['size'])))
                                        with ui.row().classes('w-full items-center gap-2 py-1 border-b border-slate-100'):
                                            if item['name'] == OTHER_LABEL:
                                                label(item['name'], 'text-xs text-slate-700 flex-1 min-w-0 path-clip')
                                            else:
                                                ui.link(item['name'], facet_explorer_url(dimension_name, item['name']),
                                                        new_tab=True).classes('text-xs no-underline text-slate-700 flex-1 min-w-0 path-clip')
                                            label(amount, 'tiny soft whitespace-nowrap')
                                            label(f'{share:.1%}', 'text-xs font-bold text-blue-700 whitespace-nowrap')
                                paging.clear()
                                if start + 20 < len(current_values):
                                    with paging:
                                        ui.button(f'显示更多（剩余 {len(current_values) - start - 20:,}）',
                                                  on_click=lambda next_start=start + 20, action=append_values:
                                                  action(next_start)).props('flat dense no-caps')

                            append_values(0)
            with ui.row().classes('w-full justify-between items-center mt-8 mb-3'):
                label(f'最近注册的 L{level} 数据集', 'section-title')
                ui.button('查看全部', on_click=lambda: ui.navigate.to('/details', new_tab=True)).props('flat no-caps size=sm')
            with ui.column().classes('surface dataset-list gap-0 w-full'):
                for item in sorted(datasets, key=lambda row: row['id'], reverse=True)[:12]:
                    with ui.row().classes('dataset-line'):
                        ui.icon('dataset' if level == 1 else 'topic').classes('text-blue-600')
                        with ui.column().classes('gap-0 min-w-0 flex-1'):
                            ui.link(item['name'], f"/details/{item['id']}", new_tab=True).classes(
                                'text-sm font-semibold no-underline text-slate-800')
                            label(item['path'], 'mono soft path-clip')
                        label(f'L{level}', 'pill')
                        label(format_bytes(item['total_bytes']), 'text-xs soft')
                if not datasets:
                    label('当前层级还没有已注册数据集。', 'empty-box w-full')
            with ui.row().classes('surface w-full p-5 mt-7 items-center gap-4'):
                ui.icon('auto_awesome', size='28px').classes('text-amber-600')
                with ui.column().classes('gap-0 flex-1'):
                    label('元信息任务', 'section-title')
                    label(f"L{level} 待处理 {stats['pending_jobs']} 项 · 已生成 {stats['metadata_count']} 个数据集",
                          'tiny soft')
                ui.button('查看与生成', icon='arrow_forward',
                          on_click=lambda: ui.navigate.to('/registry#metadata-section', new_tab=True)).props('flat no-caps')

    with main:
        with ui.row().classes('w-full items-center gap-3 mt-6 flex-wrap'):
            label('层级视角', 'text-sm font-semibold')
            level_toggle = ui.toggle({1: 'L1', 2: 'L2', 3: 'L3', 4: 'L4'}, value=1).props('dense no-caps')
            ui.space()
            label('统计口径', 'tiny soft')
            preview_mode = ui.toggle({'count': '个数', 'size': '换算大小'}, value='count').props('dense no-caps')
        dashboard_holder = ui.column().classes('w-full gap-0')
        level_toggle.on_value_change(lambda _: render_dashboard())
        preview_mode.on_value_change(lambda _: render_dashboard())
        render_dashboard()


def search_page(service: PlatformService):
    user, main = shell(service, '/details', '数据集列表', '按名称、目录路径、智能介绍和标签检索，打开完整说明。')
    if not user:
        return
    user_id = user['id']
    page_started = time.monotonic()
    with main:
        with ui.row().classes('surface w-full p-4 gap-3 items-center mt-7'):
            query = ui.input(placeholder='输入数据集名称、路径或标签').props(
                'outlined dense clearable debounce=350').classes('flex-1 min-w-48')
            level = ui.select(['全部层级', '一级', '二级', '三级', '四级'], value='全部层级').props('outlined dense').classes('w-32')
            favorites_only = ui.checkbox('只看收藏')
        count_label = label('', 'soft text-xs mt-4 mb-2')
        holder = ui.column().classes('surface dataset-list gap-0')
        page_size = 50
        page = {'index': 0}
        with ui.row().classes('w-full justify-end items-center gap-2'):
            previous_button = ui.button('上一页').props('flat dense no-caps')
            page_label = label('', 'tiny soft')
            next_button = ui.button('下一页').props('flat dense no-caps')

        def render():
            render_started = time.monotonic()
            filters = ["d.user_id=?", "d.status='active'"]
            params: list[object] = [user_id]
            needle = (query.value or '').strip()
            if needle:
                filters.append("(d.name LIKE ? OR d.name_zh LIKE ? OR d.path LIKE ? "
                               "OR d.description LIKE ? OR d.tags_json LIKE ?)")
                params.extend([f'%{needle}%'] * 5)
            if level.value != '全部层级':
                filters.append('d.level=?')
                params.append({'一级': 1, '二级': 2, '三级': 3, '四级': 4}[level.value])
            if favorites_only.value:
                filters.append('EXISTS (SELECT 1 FROM favorites f WHERE f.user_id=d.user_id AND f.dataset_id=d.id)')
            where = ' AND '.join(filters)
            with timed_stage('/details', 'count_query', user_id):
                total = service.db.one(f'SELECT COUNT(*) AS n FROM datasets d WHERE {where}', tuple(params))['n']
            page_count = max(1, (total + page_size - 1) // page_size)
            page['index'] = min(page['index'], page_count - 1)
            with timed_stage('/details', 'page_query', user_id):
                items = service.db.all(
                    f'SELECT d.id,d.name,d.path,d.level,d.total_bytes,d.tags_json FROM datasets d '
                    f'WHERE {where} ORDER BY d.level,d.path LIMIT ? OFFSET ?',
                    (*params, page_size, page['index'] * page_size))
            count_label.text = f'{total:,} 个结果'
            page_label.text = f'第 {page["index"] + 1:,} / {page_count:,} 页'
            previous_button.disable() if page['index'] == 0 else previous_button.enable()
            next_button.disable() if page['index'] + 1 >= page_count else next_button.enable()
            holder.clear()
            with holder:
                for item in items:
                    tags = json.loads(item['tags_json'] or '{}')
                    flat_tags = [v for values in tags.values() for v in values]
                    with ui.row().classes('dataset-line'):
                        ui.icon('dataset' if item['level'] == 1 else 'topic').classes('text-blue-600')
                        with ui.column().classes('gap-0 flex-1 min-w-0'):
                            ui.link(item['name'], f"/details/{item['id']}", new_tab=True).classes('text-slate-800 font-bold self-start no-underline')
                            label(item['path'], 'mono soft path-clip')
                            if flat_tags:
                                with ui.row().classes('gap-1 mt-1'):
                                    for tag in flat_tags[:4]:
                                        label(tag, 'pill')
                        label(f"L{item['level']}", 'pill')
                        label(format_bytes(item['total_bytes']), 'tiny soft')
                if not total:
                    label('没有匹配的数据集', 'empty-box w-full')
            diagnostic_logger.info('页面列表渲染 route=/details user=%s rows=%d total=%d elapsed_ms=%d',
                                   user_id, len(items), total,
                                   round((time.monotonic() - render_started) * 1000))

        def change_page(delta: int):
            page['index'] += delta
            render()

        def reset_page():
            page['index'] = 0
            render()

        previous_button.on_click(lambda: change_page(-1))
        next_button.on_click(lambda: change_page(1))

        query.on_value_change(lambda _: reset_page())
        level.on_value_change(lambda _: reset_page())
        favorites_only.on_value_change(lambda _: reset_page())
        render()
    diagnostic_logger.info('页面构建完成 route=/details user=%s elapsed_ms=%d',
                           user_id, round((time.monotonic() - page_started) * 1000))
