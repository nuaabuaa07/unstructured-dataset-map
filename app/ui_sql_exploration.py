"""Dedicated, read-only SQL exploration page."""
from __future__ import annotations

import asyncio
import json
import math
import threading
import uuid
import time
from pathlib import Path
from nicegui import ui
from .quality_recognition import propella_chart_value_labels
from .sql_exploration import clear_history, generate_sql, history, preview_target, run_query
from .ui_common import label, shell
from .diagnostics import logger as diagnostic_logger, timed_stage

EXAMPLES_PATH = Path(__file__).resolve().parent.parent / 'docs' / 'sql-exploration-examples.md'


def _chart_columns(columns: list[str], rows: list[dict]) -> tuple[str | None, str | None]:
    numeric = [col for col in columns
               if any(type(row.get(col)) in (int, float) for row in rows)]
    if not numeric:
        return None, None

    def count_metric(name: str) -> bool:
        normalized = name.strip().lower()
        return (normalized in {'n', 'count', 'cnt', 'total', 'frequency', '数量', '条数'}
                or normalized.endswith(('_count', '_cnt'))
                or normalized.startswith('count('))

    measure = next((col for col in numeric if count_metric(col)), None)
    measure = measure or next((col for col in numeric
                              if col.lower() not in {'decile', 'quartile', 'bucket', 'bin',
                                                     'rank', 'year', 'month'}), numeric[0])
    others = [col for col in columns if col != measure]
    category = (next((col for col in others if col not in numeric), None)
                or next((col for col in others
                         if col.lower() in {'decile', 'quartile', 'bucket', 'bin',
                                            'rank', 'year', 'month'}), None)
                or next(iter(others), None))
    return category, measure


def _decile_curve(columns: list[str], rows: list[dict]) -> list[dict] | None:
    names = {name.lower(): name for name in columns}
    count_name = next((names[name] for name in ('n', 'count', 'cnt', 'total')
                       if name in names), None)
    if not {'decile', 'low', 'high'} <= names.keys() or not count_name or not rows or len(rows) > 10:
        return None
    indexes = [row.get(names['decile']) for row in rows]
    if (any(type(index) not in (int, float) or not float(index).is_integer()
            or not 1 <= index <= 10 for index in indexes)
            or len(set(indexes)) != len(indexes)):
        return None
    buckets = sorted(rows, key=lambda row: row[names['decile']])
    for row in buckets:
        if (type(row.get(count_name)) not in (int, float) or row[count_name] <= 0
                or not math.isfinite(row[count_name])
                or any(type(row.get(names[field])) not in (int, float)
                       or not math.isfinite(row[names[field]]) for field in ('low', 'high'))):
            return None
    total = sum(row[count_name] for row in buckets)
    curve = [{'value': [0, buckets[0][names['low']]], 'count': 0}]
    cumulative = 0
    for row in buckets:
        cumulative += row[count_name]
        curve.append({'value': [round(100 * cumulative / total, 1), row[names['high']]],
                      'count': row[count_name]})
    return curve


def _render_decile_curve(curve: list[dict]) -> None:
    scores = [point['value'][1] for point in curve]
    unit_interval = all(0 <= score <= 1 for score in scores)
    options = {
        'title': {'text': '十分位分数分布', 'left': 'center', 'textStyle': {'fontSize': 15}},
        'tooltip': {'trigger': 'axis', ':formatter': '''(items) => {
            const point = items[0].data;
            return `累计占比：${point.value[0]}%<br/>分数：${point.value[1]}`
                + (point.count ? `<br/>本桶：${point.count} 条` : '');
        }'''},
        'grid': {'left': 60, 'right': 35, 'top': 52, 'bottom': 65},
        'xAxis': {'type': 'value', 'min': 0, 'max': 100, 'interval': 10,
                  'axisLabel': {'rotate': 40, ':formatter': '(value) => `${value}%`'}},
        'yAxis': {'type': 'value', **({'min': 0, 'max': 1} if unit_interval else {})},
        'series': [{'type': 'line', 'data': curve, 'symbol': 'circle', 'symbolSize': 8,
                    'lineStyle': {'color': '#e11d48', 'width': 3},
                    'itemStyle': {'color': '#e11d48'},
                    'areaStyle': {'color': 'rgba(244, 63, 94, 0.15)'},
                    'label': {'show': True, 'position': 'top',
                              ':formatter': '(item) => Number(item.value[1]).toFixed(3)'}}],
    }
    with ui.element('div').classes('w-full overflow-x-auto'):
        ui.echart(options).classes('w-full').style(
            f'min-width: {max(720, len(curve) * 95)}px; height: 350px')
    label('曲线按每桶最高分绘制近似分位边界；精确分位值可用 QUANTILE_CONT 查询。', 'tiny soft')


def _chart(entry):
    rows, columns, kind = entry['rows'], entry['columns'], entry['chart']
    decile_curve = _decile_curve(columns, rows)
    if decile_curve:
        _render_decile_curve(decile_curve)
        return
    category, numeric = _chart_columns(columns, rows)
    if kind not in {'bar', 'line', 'pie'} or not numeric or not category or not rows:
        return
    points = rows[:20]
    category_labels = propella_chart_value_labels(
        category, [str(row.get(category)) for row in points])
    values = [row.get(numeric) if type(row.get(numeric)) in (int, float) else 0
              for row in points]
    total = sum(value for value in values if value > 0)

    def percent(value):
        return f'{value / total * 100:.1f}%' if total and value >= 0 else '—'
    label(f'{"类别" if kind == "pie" else "横轴"}：{category} · 数值：{numeric}', 'tiny soft')
    if kind == 'pie':
        options = {'tooltip': {'trigger': 'item'}, 'series': [{'type': 'pie', 'radius': '65%',
                   'label': {'show': True,
                             ':formatter': '''(item) => item.data.original !== item.name
                                 ? `{zh|${item.name}}\\n{en|${item.data.original}}\\n{pct|${item.percent}%}`
                                 : `{zh|${item.name}}\\n{pct|${item.percent}%}`''',
                             'rich': {'zh': {'fontSize': 12, 'lineHeight': 17},
                                      'en': {'fontSize': 10, 'color': '#94a3b8', 'lineHeight': 14},
                                      'pct': {'fontSize': 11, 'lineHeight': 16}}},
                   'data': [{'name': zh, 'original': original, 'value': value}
                            for (zh, original), value in zip(category_labels, values)]}]}
    else:
        crowded_axis = len(points) > 6 or any(
            max(len(zh), len(original)) > 8 for zh, original in category_labels)
        originals = json.dumps([original for _, original in category_labels], ensure_ascii=False)
        options = {'tooltip': {'trigger': 'axis'},
                   'grid': {'bottom': 135 if crowded_axis else 35,
                            'left': 45, 'right': 20},
                   'xAxis': {'type': 'category', 'data': [zh for zh, _ in category_labels],
                             'axisLabel': {'interval': 0,
                                           'rotate': 40 if crowded_axis else 0, 'margin': 12,
                                           'overflow': 'break', 'width': 110,
                                           ':formatter': f'''(value, index) => {{
                                               const original = {originals}[index];
                                               return original !== value
                                                   ? `{{zh|${{value}}}}\\n{{en|${{original}}}}` : value;
                                           }}''',
                                           'rich': {'zh': {'fontSize': 11, 'lineHeight': 16},
                                                    'en': {'fontSize': 9, 'color': '#94a3b8',
                                                           'lineHeight': 13}}}},
                   'yAxis': {'type': 'value'},
                   'series': [{'type': kind, 'label': {'show': True, 'position': 'top'},
                               'data': [{'value': value, 'label': {'formatter': percent(value)}}
                                        for value in values]}]}
    if kind == 'pie':
        ui.echart(options).classes('w-full h-56')
    else:
        with ui.element('div').classes('w-full overflow-x-auto'):
            ui.echart(options).classes('w-full').style(
                f'min-width: {max(600, len(points) * 95)}px; '
                f'height: {340 if crowded_axis else 240}px')
    label('百分比按图中展示的最多 20 项正值合计计算。', 'tiny soft')


def _entry(entry, expanded=True, latest=False):
    title = entry.get('question') or entry['sql'].splitlines()[0][:60]
    panel = ui.expansion(f"{entry.get('created_at', '')} · {title}",
                         icon='auto_awesome' if latest else 'history',
                         value=expanded).classes('sql-explore-entry min-w-0' +
                                                 (' sql-latest-result' if latest else ''))
    with panel:
        label(entry['target_path'], 'tiny soft break-all')
        label(entry.get('scope_notice') or f"查询 {entry.get('file_count', 0)} 个文件。",
              'tiny text-amber-800' if entry.get('sampled') else 'tiny soft')
        ui.code(entry['sql'], language='sql').classes('w-full')
        label(f"展示 {len(entry['rows'])} 条" + (' · 已截断至前 50 条' if entry['truncated'] else ''), 'tiny soft')
        _chart(entry)
        if not entry['rows']:
            label('查询没有返回记录。', 'tiny soft')
        elif entry['chart'] == 'list':
            for index, row in enumerate(entry['rows'], 1):
                with ui.column().classes('record-card w-full gap-1'):
                    label(f'条目 {index}', 'tiny font-semibold')
                    ui.code(json.dumps(row, ensure_ascii=False, indent=2), language='json').classes('w-full')
        else:
            columns = [{'name': name, 'label': name, 'field': name, 'align': 'left'}
                       for name in entry['columns']]
            rows = [{'__row': index, **row} for index, row in enumerate(entry['rows'])]
            ui.table(columns=columns, rows=rows, row_key='__row',
                     pagination={'rowsPerPage': 10}).classes('w-full')
    return panel


def sql_exploration_page(service):
    user, main = shell(service, '/sql-exploration', 'SQL 探查',
                       '选择叶子数据目录，预览字段，然后运行只读 SQL 查询。')
    if not user:
        return
    uid = user['id']
    page_started = time.monotonic()
    with timed_stage('/sql-exploration', 'endpoint_groups', uid):
        groups = service.endpoint_groups(uid)
    options = {item['id']: item['name'] for item in groups}
    default = service.settings(uid).get('metadata_llm_group_id')
    if default not in options:
        default = groups[0]['id'] if groups else None
    with timed_stage('/sql-exploration', 'history', uid):
        entries = history(service, uid)
    history_panels = []
    last_generated_question = ''
    busy = False
    active_cancel = None
    preview_version = 0
    selected_target = entries[-1]['target_path'] if entries else ''
    latest_result_id = None

    with main:
        with ui.row().classes('w-full items-start gap-4 mt-4 sql-explore-layout'):
            with ui.column().classes('sql-explore-sidebar gap-3'):
                with ui.column().classes('surface w-full gap-2 p-3'):
                    label('查询目标', 'section-title')
                    label('选择已注册叶子数据集，或填写授权范围内的目录、文件路径。', 'tiny soft')
                    search_input = ui.input('搜索已注册数据集', placeholder='名称或路径').props(
                        'outlined dense clearable debounce=300').classes('w-full')
                    with search_input:
                        with ui.menu().props('anchor="bottom left" self="top left" no-parent-event')\
                                .classes('sql-search-menu') as matches_menu:
                            matches = ui.column().classes('w-full gap-0')
                    target_input = ui.input('目录或文件的绝对路径', value=selected_target).props(
                        'outlined dense debounce=700').classes('w-full')
                with ui.column().classes('surface w-full gap-2 p-3'):
                    label('最近查询目标', 'section-title')
                    label('点击路径继续查询；记录保留 7 天。', 'tiny soft')
                    recent_holder = ui.column().classes('w-full gap-1 sql-recent-scroll')
                with ui.column().classes('surface w-full gap-2 p-3'):
                    label('目标样例', 'section-title')
                    preview_status = label('填写路径后显示两条样例和字段名。', 'tiny soft')
                    preview_holder = ui.column().classes('w-full gap-2 sql-preview-scroll')
            with ui.column().classes('sql-explore-main gap-3'):
                with ui.column().classes('surface w-full p-3 gap-2'):
                    with ui.row().classes('w-full items-center gap-2'):
                        label('编写 SQL', 'section-title flex-1')
                        examples_button = ui.button('语法样例', icon='help_outline').props(
                            'flat dense no-caps size=sm').classes('text-blue-600')
                    with ui.dialog() as examples_dialog, ui.card().classes(
                            'sql-examples-dialog w-full p-4 gap-2'):
                        with ui.row().classes('w-full items-center'):
                            label('SQL 探查样例', 'section-title flex-1')
                            ui.button(icon='close', on_click=examples_dialog.close).props(
                                'flat round dense').tooltip('关闭')
                        with ui.scroll_area().classes('w-full flex-1 min-h-0'):
                            ui.markdown(EXAMPLES_PATH.read_text(encoding='utf-8')).classes(
                                'sql-examples-content w-full pr-3')
                    examples_button.on_click(examples_dialog.open)
                    with ui.row().classes('w-full gap-2 items-end'):
                        group_select = ui.select(options, value=default, label='AI Endpoint Group').props(
                            'outlined dense').classes('w-40')
                        question_input = ui.input('你说我查...', placeholder='例如：按类型统计数量').props(
                            'outlined dense').classes('flex-1 min-w-48')
                        generate_button = ui.button('生成 SQL', icon='auto_awesome').props('outline dense no-caps')
                        generate_submit_button = ui.button('生成并提交查询', icon='play_arrow').props(
                            'color=primary dense no-caps')
                        stop_button = ui.button('终止', icon='stop').props(
                            'outline dense no-caps color=negative')
                        stop_button.disable()
                    sql_input = ui.textarea('SQL 语句', value='SELECT * FROM records LIMIT 20').props(
                        'outlined rows=4').classes('w-full mono')
                    with ui.row().classes('w-full items-center gap-2'):
                        label('只读 SELECT；单次最多 30 秒，展示前 50 条。', 'tiny soft flex-1')
                        submit_button = ui.button('提交查询', icon='play_arrow').props('color=primary no-caps')
                    status = label('', 'tiny text-blue-600')
                with ui.column().classes('surface w-full p-3 gap-2'):
                    with ui.row().classes('w-full items-center'):
                        label('查询历史 · 保留 7 天', 'section-title flex-1')
                        ui.button('全部展开', icon='unfold_more',
                                  on_click=lambda: set_history_expanded(True)).props(
                            'flat dense no-caps')
                        ui.button('全部折叠', icon='unfold_less',
                                  on_click=lambda: set_history_expanded(False)).props(
                            'flat dense no-caps')
                        ui.button('清理历史', icon='delete_sweep', on_click=lambda: clear_entries()).props(
                            'flat dense no-caps color=negative')
                    history_holder = ui.element('div').classes('sql-explore-grid w-full')

    def render_recent():
        recent_holder.clear()
        latest = {}
        for entry in reversed(entries):
            latest.setdefault(entry['target_path'], entry)
        with recent_holder:
            if not latest:
                label('暂无查询目标。', 'tiny soft')
            for path, entry in list(latest.items())[:30]:
                with ui.column().classes('w-full min-w-0 gap-0 border-b border-slate-100 py-1'):
                    ui.button(entry['target_name'], icon='folder_open',
                              on_click=lambda p=path: choose_target(p)).props(
                        'flat dense no-caps align=left').classes(
                            'sql-recent-name w-full text-left').tooltip(path)
                    label(entry.get('created_at', ''), 'tiny soft')

    def render_history():
        history_holder.clear()
        history_panels.clear()
        current_entries = [entry for entry in reversed(entries)
                           if entry['target_path'] == selected_target]
        with history_holder:
            if not selected_target:
                label('选择查询目标后显示该目标的历史结果。', 'soft text-sm')
            elif not current_entries:
                label('当前目标还没有查询记录。', 'soft text-sm')
            for entry in current_entries:
                is_latest = entry.get('id') == latest_result_id
                if is_latest:
                    with ui.element('div').props(f'id=sql-result-{entry["id"]}').classes('min-w-0'):
                        history_panels.append(_entry(entry, latest=True))
                else:
                    history_panels.append(_entry(entry))
        render_recent()

    def set_history_expanded(expanded):
        for panel in history_panels:
            panel.value = expanded

    def choose_target(path):
        nonlocal selected_target
        selected_target = path
        target_input.value = path
        search_input.value = ''
        matches.clear()
        matches_menu.close()
        render_history()

    def refresh_matches():
        matches.clear()
        term = str(search_input.value or '').strip()
        if not term:
            matches_menu.close()
            return
        pattern = '%' + term.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
        rows = service.db.all('''SELECT d.name,d.path FROM datasets d
            WHERE d.user_id=? AND d.status='active' AND d.direct_data_files>0
              AND NOT EXISTS (SELECT 1 FROM datasets c WHERE c.user_id=d.user_id
                              AND c.parent_id=d.id AND c.status='active')
              AND (d.name LIKE ? ESCAPE '\\' OR d.name_zh LIKE ? ESCAPE '\\'
                   OR d.path LIKE ? ESCAPE '\\')
            ORDER BY d.level DESC,d.path LIMIT 30''', (uid, pattern, pattern, pattern))
        with matches:
            for row in rows:
                with ui.button(on_click=lambda p=row['path']: choose_target(p)).props(
                        'flat no-caps align=left').classes('sql-search-result w-full text-left'):
                    with ui.column().classes('w-full min-w-0 gap-0'):
                        label(row['name'], 'font-medium break-all')
                        label(row['path'], 'text-xs soft break-all')
        if rows:
            matches_menu.open()
        else:
            matches_menu.close()

    async def load_preview(path):
        nonlocal preview_version, selected_target, last_generated_question
        preview_version += 1
        current = preview_version
        selected_target = path.strip()
        render_history()
        preview_holder.clear()
        last_generated_question = ''
        if not path.strip():
            preview_status.text = '填写路径后显示两条样例和字段名。'
            return
        preview_status.text = '正在读取两条样例…'
        try:
            result = await asyncio.to_thread(preview_target, service, uid, path)
            if current != preview_version or str(target_input.value or '') != path:
                return
            preview_status.text = result['scope_notice']
            with preview_holder:
                label('字段：' + ', '.join(result['columns']), 'tiny font-semibold break-all')
                for index, row in enumerate(result['rows'], 1):
                    with ui.column().classes('record-card w-full gap-1'):
                        label(f'样例 {index}', 'tiny font-semibold')
                        ui.code(json.dumps(row, ensure_ascii=False, indent=2), language='json').classes('w-full')
                if not result['rows']:
                    label('目标中没有可展示的记录。', 'tiny soft')
        except Exception as exc:
            if current == preview_version:
                preview_status.text = str(exc)

    def clear_entries():
        clear_history(service, uid)
        entries.clear()
        render_history()
        ui.notify('查询历史已清理')

    async def execute_query(question, cancel_event):
        nonlocal selected_target, latest_result_id
        status.text = '正在执行 SQL 查询…'
        result = await asyncio.to_thread(run_query, service, uid,
            str(target_input.value or ''), str(sql_input.value or ''),
            question=question, group_id=int(group_select.value) if group_select.value else None,
            cancelled=cancel_event)
        stop_button.disable()
        entries.append(result)
        selected_target = result['target_path']
        latest_result_id = result['id']
        render_history()
        status.text = f"查询完成，展示 {len(result['rows'])} 条结果。{result['scope_notice']}"
        await asyncio.sleep(0.1)
        ui.run_javascript(f'document.getElementById("sql-result-{result["id"]}")?.scrollIntoView('
                          '{behavior:"smooth",block:"start"})')

    async def generate(and_submit=False):
        nonlocal busy, active_cancel, last_generated_question
        if busy:
            return
        if not group_select.value:
            ui.notify('请先选择 AI Endpoint Group', type='warning')
            return
        busy = True
        active_cancel = threading.Event()
        generate_button.disable()
        generate_submit_button.disable()
        submit_button.disable()
        stop_button.enable()
        status.text = '正在生成 SQL…'
        trace_id = uuid.uuid4().hex[:10]
        generated = False
        try:
            request = str(question_input.value or '')
            sql_input.value = await asyncio.to_thread(generate_sql, service, uid,
                str(target_input.value or ''), request, int(group_select.value),
                trace_id=trace_id, cancelled=active_cancel)
            generated = True
            last_generated_question = request
            if and_submit:
                await execute_query(request, active_cancel)
            else:
                scope = str(preview_status.text or '')
                status.text = ('SQL 已生成。' + (scope if '选取' in scope else '') +
                               '请检查语句后提交。')
        except InterruptedError:
            status.text = '已终止本次操作。'
        except Exception as exc:
            status.text = str(exc) if generated else f'{exc}（追踪号 {trace_id}）'
        finally:
            busy = False
            active_cancel = None
            generate_button.enable()
            generate_submit_button.enable()
            submit_button.enable()
            stop_button.disable()

    async def generate_and_submit():
        await generate(and_submit=True)

    async def generate_only():
        await generate()

    async def submit():
        nonlocal busy, active_cancel
        if busy:
            return
        busy = True
        active_cancel = threading.Event()
        generate_button.disable()
        generate_submit_button.disable()
        submit_button.disable()
        stop_button.enable()
        try:
            await execute_query(str(question_input.value or '') or
                                last_generated_question, active_cancel)
        except InterruptedError:
            status.text = '已终止本次操作。'
        except Exception as exc:
            status.text = str(exc)
        finally:
            busy = False
            active_cancel = None
            generate_button.enable()
            generate_submit_button.enable()
            submit_button.enable()
            stop_button.disable()

    def stop_operation():
        if active_cancel and not active_cancel.is_set():
            active_cancel.set()
            stop_button.disable()
            status.text = '正在终止本次操作…'

    search_input.on_value_change(lambda _: refresh_matches())
    target_input.on_value_change(lambda _: asyncio.create_task(load_preview(str(target_input.value or ''))))
    generate_button.on_click(generate_only)
    generate_submit_button.on_click(generate_and_submit)
    question_input.on('keydown.enter', lambda _: generate_and_submit())
    stop_button.on_click(stop_operation)
    submit_button.on_click(submit)
    render_history()
    if selected_target:
        asyncio.create_task(load_preview(selected_target))
    diagnostic_logger.info('页面构建完成 route=/sql-exploration user=%s history=%d elapsed_ms=%d',
                           uid, len(entries), round((time.monotonic() - page_started) * 1000))
