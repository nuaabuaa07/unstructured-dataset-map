"""Imported lineage list plus an interactive graph for the selected dataset."""

from __future__ import annotations

import asyncio
from queue import Empty, Queue
import re
from collections import defaultdict
from pathlib import Path, PurePosixPath

from nicegui import app, ui

from .lineage import BASE_COLUMNS, _header_key, lineage_search_with_ancestors
from .ui_common import label


EXAMPLE_GRAPH = '''
flowchart LR
    raw["原始语料<br/>raw_corpus"] -->|PPL 识别打标| ppl["PPL 分值<br/>ppl_scored"]
    ppl -->|质量评分| quality["质量分<br/>quality_scored"]
    quality -->|按分值过滤| filtered["过滤结果<br/>quality_filtered"]
    filtered -->|去重| deduped["去重结果<br/>deduped"]
    deduped -->|提取 QA| qa["QA 数据<br/>qa_extracted"]
    deduped -->|改写| rewrite["改写数据<br/>rewritten"]
    classDef source fill:#e8f1ff,stroke:#3974c6,color:#173f75,stroke-width:2px;
    classDef scored fill:#f1ecff,stroke:#8064c7,color:#422d7f,stroke-width:2px;
    classDef refined fill:#e7f7f1,stroke:#269775,color:#12674f,stroke-width:2px;
    classDef branch fill:#fff2df,stroke:#d79839,color:#885915,stroke-width:2px;
    class raw source;
    class ppl,quality scored;
    class filtered,deduped refined;
    class qa,rewrite branch;
'''


def _short(value: str, limit: int = 72) -> str:
    value = re.sub(r'\s+', ' ', value or '').strip()
    return value if len(value) <= limit else value[:limit - 1] + '…'


def _mermaid_text(value: str) -> str:
    return _short(value, 52).replace('"', "'").replace('[', '(').replace(']', ')')


def _display_field_name(field: str) -> str:
    if '原始来源目录' in field:
        return field.replace('原始来源目录', '上游来源目录')
    if field in {'来源目录', '输入目录'}:
        return '上游来源目录'
    return field


def _table_fields(source_fields: list[str], show_all: bool) -> list[tuple[str, str, str]]:
    """Return (source header, display header, canonical fallback) in display order."""
    if show_all:
        return [(field, _display_field_name(field), '') for field in source_fields]
    selected = []
    for key, title, fallback in (
        ('dataset_name', '数据集名', 'dataset_name'),
        ('size_text', '大小', 'size_text'),
        ('storage_path', '保存路径', 'storage_path'),
    ):
        header = next((field for field in source_fields if any(
            _header_key(alias) in _header_key(field) for alias in BASE_COLUMNS[key])), title)
        selected.append((header, title, fallback))
    return selected


def _table_column_width(title: str, values: list[str], *, minimum: int = 86,
                        maximum: int = 230) -> int:
    def text_width(value: str) -> int:
        first_line = str(value or '').split('\n', 1)[0]
        return sum(12 if ord(character) > 127 else 7 for character in first_line[:60])
    return min(maximum, max(minimum, max([text_width(title),
                                           *(text_width(value) for value in values)] or [0]) + 24))


def _graph(items: list[dict]) -> str:
    if not items:
        return EXAMPLE_GRAPH
    ids = {item['id'] for item in items}
    lines = ['flowchart LR']
    for item in items:
        title = item.get('current_step') or item['version'] or item['subset_name'] or '未命名步骤'
        note = item['size_text'] or item['file_format']
        lines.append(f'    n{item["id"]}["{_mermaid_text(title)}' +
                     (f'<br/>{_mermaid_text(note)}' if note else '') + '"]')
    for item in items:
        if item['parent_item_id'] in ids:
            process = item.get('current_step') or '生成'
            lines.append(f'    n{item["parent_item_id"]} -->|{_mermaid_text(process)}| n{item["id"]}')
    linked = ','.join(f'n{item["id"]}' for item in items if item['matched_dataset_id'])
    missing = ','.join(f'n{item["id"]}' for item in items if not item['matched_dataset_id'])
    lines.extend([
        '    classDef linked fill:#e7f7f1,stroke:#269775,color:#12674f,stroke-width:2px;',
        '    classDef missing fill:#fff2df,stroke:#d79839,color:#885915,stroke-width:2px;',
    ])
    if linked:
        lines.append(f'    class {linked} linked;')
    if missing:
        lines.append(f'    class {missing} missing;')
    return '\n'.join(lines)


def lineage_design_view(service, user_id: int):
    """Render the imported spreadsheet tree and a selected lineage graph."""
    state = {'items': service.lineage_tree_items(user_id)}
    state['group_page'] = 0
    expanded: set[tuple] = set()
    state['initialized'] = False
    state['edit_mode'] = False
    groups = service.endpoint_groups(user_id)
    group_options = {group['id']: group['name'] for group in groups}
    preferred_group = service.settings(user_id).get('metadata_llm_group_id')
    if preferred_group not in group_options:
        preferred_group = groups[0]['id'] if groups else None

    async def upload_proxy(event):
        await import_file(event)

    with ui.column().classes('lineage-view w-full gap-4') as root:
        with ui.column().classes('surface w-full gap-3 p-4'):
            with ui.row().classes('w-full items-start justify-between gap-3 flex-wrap'):
                with ui.column().classes('gap-1'):
                    with ui.row().classes('items-center gap-2'):
                        ui.icon('table_rows', size='22px').classes('text-blue-600')
                        label('平铺血缘关系', 'section-title')
                    label('按原始数据集展开下游处理节点。', 'text-xs soft')
                with ui.row().classes('items-center gap-1 flex-wrap'):
                    expand_button = ui.button('展开当前页', icon='unfold_more').props('flat dense no-caps')
                    expand_all_button = ui.button('全部展开折叠', icon='account_tree').props(
                        'flat dense no-caps')
                    collapse_button = ui.button('全部折叠', icon='unfold_less').props('flat dense no-caps')
                    edit_toggle = ui.switch('编辑模式', value=False).props('dense').classes('text-xs')
                    rematch_button = ui.button('重新关联', icon='link').props('outline dense no-caps')
                    use_llm = ui.checkbox('LLM 识别', value=bool(groups)).props('dense size=sm').classes(
                        'lineage-llm-toggle ml-2 text-xs text-slate-500')
                    use_llm.tooltip('识别版本说明中不规范的前置节点描述')
                    lineage_group = ui.select(group_options, value=preferred_group,
                                               label='Endpoint Group').props(
                        'outlined dense clearable').classes('lineage-llm-group w-40 text-xs')
                    lineage_group.set_visibility(bool(use_llm.value))
                    use_llm.on_value_change(lambda event: lineage_group.set_visibility(bool(event.value)))
                    reopen_progress = ui.button('识别过程', icon='fact_check').props('flat dense no-caps')
                    reopen_progress.set_visibility(False)
                    import_button = ui.button('导入 Excel', icon='upload_file').props('color=primary dense no-caps')
                    server_import_button = ui.button('导入服务器 Excel 文件', icon='dns').props(
                        'outline dense no-caps')
            if not groups:
                use_llm.disable()
                lineage_group.disable()
            with ui.row().classes('w-full items-center justify-between gap-2 flex-wrap'):
                search_input = ui.input('快速检索', placeholder='名称、步骤、路径或任意 Excel 字段').props(
                    'outlined dense clearable debounce=250').classes('w-full max-w-[520px]')
                show_all_fields = ui.switch('显示所有字段', value=False).props('dense').classes(
                    'text-xs text-slate-600')
            summary = label('', 'tiny soft')
            result_holder = ui.column().classes('w-full gap-2')
            with ui.element('div').classes('hidden'):
                uploader = ui.upload(on_upload=upload_proxy, auto_upload=True,
                                     max_file_size=30_000_000).props('accept=.xlsx')

        with ui.dialog() as import_dialog:
            with ui.card().classes('w-[min(920px,95vw)] max-h-[88vh] gap-3'):
                with ui.row().classes('w-full items-center'):
                    label('Excel 血缘识别过程', 'section-title')
                    ui.space()
                    ui.button('暂时收起', icon='remove', on_click=import_dialog.close).props(
                        'flat dense no-caps')
                progress_summary = label('正在读取 Excel…', 'text-sm soft')
                with ui.scroll_area().classes('w-full h-[58vh]'):
                    progress_list = ui.column().classes('w-full gap-2')
                with ui.row().classes('w-full justify-end'):
                    close_progress = ui.button('查看列表', on_click=import_dialog.close).props(
                        'color=primary no-caps')
                    close_progress.disable()

        with ui.dialog() as server_import_dialog:
            with ui.card().classes('w-[min(680px,95vw)] gap-3'):
                label('导入服务器 Excel 文件', 'section-title')
                label('请先把 .xlsx 文件上传到服务器指定目录，再填写绝对路径或相对文件名。',
                      'text-sm soft')
                server_directory = str(service.lineage_import_directory())
                label(f'允许目录：{server_directory}', 'tiny mono break-all')
                server_path = ui.input('服务器 Excel 路径',
                                       placeholder=f'{server_directory}/lineage.xlsx').props(
                    'outlined dense clearable').classes('w-full')
                with ui.row().classes('w-full justify-end gap-2'):
                    ui.button('取消', on_click=server_import_dialog.close).props('flat dense no-caps')
                    server_confirm = ui.button('确定并导入', icon='play_arrow').props(
                        'color=primary dense no-caps')

        with ui.dialog() as links_dialog:
            with ui.card().classes('w-[min(650px,95vw)] gap-3'):
                label('人工补录血缘关联', 'section-title')
                links_holder = ui.column().classes('w-full gap-3')

        with ui.dialog() as node_dialog:
            with ui.card().classes('w-[min(760px,95vw)] max-h-[90vh] gap-3'):
                node_holder = ui.column().classes('w-full gap-3')

        with ui.dialog() as delete_dialog:
            with ui.card().classes('w-[min(520px,95vw)] gap-3'):
                delete_holder = ui.column().classes('w-full gap-3')

        with ui.column().classes('surface w-full gap-3 p-4') as preview:
            with ui.row().classes('w-full items-center gap-2'):
                ui.icon('account_tree', size='22px').classes('text-blue-600')
                preview_title = label('交互设计预览', 'section-title')
                label('实际导入链路', 'pill good-pill')
                ui.space()
                ui.button('收起', icon='expand_less', on_click=lambda: preview.set_visibility(False)).props(
                    'flat dense no-caps')
            preview_hint = label('', 'text-xs soft')
            with ui.row().classes('w-full gap-3 flex-nowrap items-stretch lineage-workspace'):
                with ui.column().classes('lineage-canvas flex-1 min-w-0 gap-2'):
                    with ui.element('div').classes('lineage-graph-scroll w-full') as graph_holder:
                        pass
                    label('绿色节点已关联平台注册数据集，橙色节点尚未关联。点击节点查看版本信息。',
                          'tiny soft px-2 pb-1')
                with ui.column().classes('lineage-inspector gap-2') as inspector:
                    pass
        preview.set_visibility(False)

        with ui.expansion('查看固定交互示例', icon='schema', value=False).classes('surface w-full p-2'):
            label('示例数据不写入平台，仅用于说明打标、过滤、去重和分支产物的呈现方式。', 'tiny soft px-2')
            ui.mermaid(EXAMPLE_GRAPH, config={
                'theme': 'base', 'securityLevel': 'strict',
                'flowchart': {'curve': 'basis', 'nodeSpacing': 45, 'rankSpacing': 90},
            }).classes('lineage-graph min-h-[330px]')

    def show_inspector(item: dict):
        inspector.clear()
        with inspector:
            label('当前血缘记录', 'tiny soft')
            label(item.get('current_step') or item['version'] or item['subset_name'],
                  'text-base font-bold break-all')
            if item['processes']:
                with ui.row().classes('gap-1 flex-wrap'):
                    for process in item['processes']:
                        label(process, 'pill')
            for title, value in (
                ('累计处理过程', item['version']),
                ('存储目录', item['storage_path']), ('上游来源目录', item['source_path']),
                ('平台数据集', item['matched_dataset_path'] or '未关联'),
                ('上游平台数据集', item.get('upstream_dataset_path') or ''),
                ('前置节点识别', ('LLM' if item.get('parent_method') == 'llm' else '目录/版本规则') +
                 (f" · {item.get('parent_reason')}" if item.get('parent_reason') else '')),
            ):
                if value:
                    label(title, 'tiny soft mt-1')
                    label(value, 'tiny mono break-all')

    def show_preview(group_items: list[dict], name: str):
        preview_title.text = f'交互设计预览 · {name}'
        preview_hint.text = f'根据导入表中的上游来源目录、保存路径和版本步骤生成，共 {len(group_items)} 个节点。'
        graph_holder.clear()
        inspector.clear()
        by_id = {item['id']: item for item in group_items}
        with graph_holder:
            ui.mermaid(_graph(group_items), config={
                'theme': 'base', 'securityLevel': 'strict',
                'flowchart': {'curve': 'basis', 'nodeSpacing': 45, 'rankSpacing': 80},
            }, on_node_click=lambda event: show_inspector(
                by_id.get(int(str(event.node_id).removeprefix('n')), group_items[0]))).classes('lineage-graph')
        show_inspector(group_items[0])
        preview.set_visibility(True)
        ui.run_javascript("document.querySelector('.lineage-workspace')?.scrollIntoView({behavior:'smooth',block:'start'})")

    def manual_registration(item: dict, upstream: bool = False):
        path = item['source_path'] if upstream else item['storage_path']
        if not path and not upstream and item['parent_item_id']:
            parent = next((row for row in state['items'] if row['id'] == item['parent_item_id']), None)
            path = parent['storage_path'] if parent else ''
        app.storage.user['manual_dataset_prefill'] = {
            'path': path,
            'name': (PurePosixPath(path).name if upstream and path else
                     item['subset_name'] or item['dataset_name'] or (PurePosixPath(path).name if path else '')),
        }
        ui.navigate.to('/registry#manual-dataset', new_tab=True)

    def edit_links(item: dict):
        links_holder.clear()
        def find_dataset_options(needle: str = ''):
            pattern = f"%{needle.strip()}%"
            rows = service.db.all('''SELECT id,name,path FROM datasets
                WHERE user_id=? AND status='active'
                  AND (name LIKE ? OR name_zh LIKE ? OR path LIKE ?)
                ORDER BY name,path LIMIT 100''', (user_id, pattern, pattern, pattern))
            options = {row['id']: f"{row['name']} · {row['path']}" for row in rows}
            for dataset_id in (item['matched_dataset_id'], item.get('upstream_dataset_id')):
                if dataset_id and dataset_id not in options:
                    row = service.db.one('SELECT id,name,path FROM datasets WHERE user_id=? AND id=?',
                                         (user_id, dataset_id))
                    if row:
                        options[row['id']] = f"{row['name']} · {row['path']}"
            return options

        dataset_options = find_dataset_options()
        parent_options = {row['id']: f"{row.get('current_step') or row['version'] or row['subset_name']} · {row['storage_path']}"
                          for row in state['items'] if row['id'] != item['id']
                          and row['import_id'] == item['import_id']
                          and row['dataset_name'] == item['dataset_name']}
        with links_holder:
            label(f"{item['dataset_name']} · {item.get('current_step') or item['version']}",
                  'text-sm font-semibold')
            label('Excel 原始字段保持不变；这里只补充平台注册数据集与直接上游关系。', 'tiny soft')
            label('上游血缘节点是本次导入中的前一步；上游平台数据集是平台注册的前一步产物。',
                  'tiny soft')
            with ui.row().classes('w-full items-center gap-2'):
                dataset_search = ui.input('搜索平台数据集名称或路径').props('outlined dense').classes('flex-1')
                search_button = ui.button('搜索').props('outline dense no-caps')
            label('每次最多显示 100 个匹配数据集；当前已关联的数据集始终保留在选项中。', 'tiny soft')
            current_select = ui.select(dataset_options, value=item['matched_dataset_id'],
                                       label='当前产出对应的平台数据集').props(
                'outlined dense clearable use-input input-debounce=0').classes('w-full')
            parent_select = ui.select(parent_options, value=item['parent_item_id'],
                                      label='直接上游血缘节点').props(
                'outlined dense clearable use-input input-debounce=0').classes('w-full')
            upstream_select = ui.select(dataset_options, value=item.get('upstream_dataset_id'),
                                        label='直接上游平台数据集（可选）').props(
                'outlined dense clearable use-input input-debounce=0').classes('w-full')

            def search_datasets():
                options = find_dataset_options(dataset_search.value or '')
                current_select.options = options
                upstream_select.options = options
                current_select.update()
                upstream_select.update()

            search_button.on_click(search_datasets)
            with ui.row().classes('w-full justify-between items-center'):
                with ui.row().classes('gap-1'):
                    ui.button('创建当前数据集', icon='add',
                              on_click=lambda i=item: manual_registration(i)).props('flat dense no-caps')
                    ui.button('创建上游数据集', icon='add_link',
                              on_click=lambda i=item: manual_registration(i, True)).props('flat dense no-caps')
                with ui.row().classes('gap-2'):
                    ui.button('取消', on_click=links_dialog.close).props('flat dense no-caps')
                    def save_links():
                        try:
                            service.set_lineage_links(user_id, item['id'], current_select.value,
                                                      parent_select.value, upstream_select.value)
                            links_dialog.close()
                            render_list()
                            if state.get('refresh_progress'):
                                state['refresh_progress']()
                            ui.notify('人工关联已保存', type='positive')
                        except Exception as exc:
                            ui.notify(str(exc), type='negative')
                    ui.button('保存关联', on_click=save_links).props('color=primary dense no-caps')
        links_dialog.open()

    def toggle(key: tuple):
        if key in expanded:
            expanded.remove(key)
        else:
            expanded.add(key)
        render_list()

    def edit_node(item: dict, relation: str | None = None):
        node_holder.clear()
        is_new = relation is not None
        heading = ('新增下游节点' if relation == 'child' else '新增平级节点'
                   if relation == 'sibling' else '修改节点字段')
        source = item['display_fields'] if not is_new else {}
        fields = list(state['source_fields'])
        for key, required in (('dataset_name', '数据集名'), ('version', '版本说明'),
                              ('subset', '子数据集说明'), ('storage_path', '保存路径'),
                              ('source_path', '上游来源目录')):
            if not any(any(_header_key(alias) in _header_key(field)
                           for alias in BASE_COLUMNS[key]) for field in fields):
                fields.append(required)
        controls = {}
        with node_holder:
            with ui.row().classes('w-full items-center'):
                label(heading, 'section-title')
                ui.space()
                ui.button(icon='close', on_click=node_dialog.close).props('flat round dense')
            label('保存后自动按保存路径重新关联；Excel 原始行仍保留，可继续查看。', 'tiny soft')
            with ui.scroll_area().classes('w-full h-[58vh]'):
                with ui.column().classes('w-full gap-2 pr-3'):
                    for field in fields:
                        value = source.get(field, '')
                        if is_new and field == '数据集名':
                            value = item['dataset_name']
                        if (is_new and relation == 'child' and any(
                                _header_key(alias) in _header_key(field)
                                for alias in BASE_COLUMNS['source_path'])):
                            value = item['storage_path']
                        controls[field] = ui.textarea(_display_field_name(field), value=value).props(
                            'outlined dense autogrow').classes('w-full text-xs')
            with ui.row().classes('w-full justify-end gap-2'):
                ui.button('取消', on_click=node_dialog.close).props('flat dense no-caps')
                def save_node():
                    try:
                        values = {name: control.value or '' for name, control in controls.items()}
                        if is_new:
                            if not values.get('版本说明') and not values.get('保存路径'):
                                raise ValueError('请至少填写版本说明或保存路径')
                            new_id = service.create_lineage_node(user_id, item['id'], relation, values)
                            expanded.add(('item', item['id'] if relation == 'child' else item['parent_item_id']))
                            expanded.add(('item', new_id))
                        else:
                            service.save_lineage_node(user_id, item['id'], values)
                        node_dialog.close()
                        render_list()
                        ui.notify('血缘节点已保存', type='positive')
                    except Exception as exc:
                        ui.notify(str(exc), type='negative')
                ui.button('保存', on_click=save_node).props('color=primary dense no-caps')
        node_dialog.open()

    def confirm_delete(item: dict):
        delete_holder.clear()
        with delete_holder:
            label('删除血缘节点', 'section-title')
            label(f"确定删除“{item.get('current_step') or item['version'] or '未命名节点'}”？其下游节点会接到当前节点的上游；本次修改不能直接撤销。",
                  'text-sm')
            with ui.row().classes('w-full justify-end gap-2'):
                ui.button('取消', on_click=delete_dialog.close).props('flat dense no-caps')
                def do_delete():
                    try:
                        service.delete_lineage_node(user_id, item['id'])
                        delete_dialog.close()
                        render_list()
                        ui.notify('血缘节点已删除', type='positive')
                    except Exception as exc:
                        ui.notify(str(exc), type='negative')
                ui.button('删除', on_click=do_delete).props('color=negative dense no-caps')
        delete_dialog.open()

    def edit_cell(cell, item: dict, field: str):
        value = item['display_fields'].get(field, '')
        cell.clear()
        with cell:
            with ui.column().classes('w-full gap-1'):
                editor = ui.textarea(value=value).props('dense outlined autogrow').classes(
                    'w-full min-w-[170px] text-xs')
                with ui.row().classes('gap-0 flex-nowrap'):
                    def save_cell():
                        try:
                            service.save_lineage_node(user_id, item['id'], {field: editor.value or ''})
                            render_list()
                            ui.notify(f'{_display_field_name(field)} 已保存', type='positive')
                        except Exception as exc:
                            ui.notify(str(exc), type='negative')
                    ui.button(icon='check', on_click=save_cell).props(
                        'flat round dense size=xs color=positive').tooltip('保存字段')
                    ui.button(icon='close', on_click=render_list).props(
                        'flat round dense size=xs').tooltip('取消')

    def table_node(item: dict, depth: int, children: dict[int, list[dict]],
                   group_items: list[dict], dataset_name: str, visited: set[int],
                   *, search_mode: bool = False, matching_ids: set[int] | None = None):
        if item['id'] in visited:
            return
        visited.add(item['id'])
        key = ('item', item['id'])
        descendants = children.get(item['id'], [])
        is_context = search_mode and matching_ids is not None and item['id'] not in matching_ids
        with ui.element('tr').classes('lineage-node-row' + (' lineage-context-row' if is_context else '')):
            with ui.element('td'):
                with ui.row().classes('items-center gap-0 flex-nowrap'):
                    ui.button(icon='edit_note', on_click=lambda i=item: edit_node(i)).props(
                        'flat round dense size=xs').tooltip('修改字段')
                    ui.button(icon='account_tree', on_click=lambda i=item: edit_links(i)).props(
                        'flat round dense size=xs').tooltip('人工编辑关联')
                    with ui.button(icon='more_vert').props('flat round dense size=xs'):
                        with ui.menu():
                            ui.menu_item('新增下游节点', on_click=lambda i=item: edit_node(i, 'child'))
                            ui.menu_item('新增平级节点', on_click=lambda i=item: edit_node(i, 'sibling'))
                            ui.separator()
                            ui.menu_item('删除节点', on_click=lambda i=item: confirm_delete(i))
                    ui.button(icon='visibility',
                              on_click=lambda rows=group_items, name=dataset_name: show_preview(rows, name)).props(
                        'flat round dense size=xs').tooltip('显示交互预览')
            with ui.element('td'):
                if item['matched_dataset_id']:
                    with ui.row().classes('items-center gap-1 flex-nowrap'):
                        ui.icon('check_circle', size='16px').classes('text-emerald-600').tooltip(
                            {'exact': '精确路径命中', 'descendant': '从存储目录向下命中',
                             'manual': '人工关联'}.get(item['match_method'], '已关联'))
                        ui.link(item['matched_dataset_name'] or '已关联',
                                f"/details/{item['matched_dataset_id']}", new_tab=True).classes(
                            'lineage-ellipsis text-xs text-emerald-700 no-underline').tooltip(
                            item['matched_dataset_path'] or '')
                else:
                    ui.button('未关联', icon='cancel', on_click=lambda i=item: edit_links(i)).props(
                        'flat dense no-caps color=negative size=xs').tooltip('点击人工补录关联')
            with ui.element('td').classes('lineage-name-cell'):
                with ui.row().classes('items-center gap-1 flex-nowrap min-w-0').style(
                    f'padding-left:{min(depth, 12) * 17}px'):
                    if descendants:
                        if search_mode:
                            ui.icon('expand_more', size='17px').classes('lineage-fold')
                        else:
                            ui.button(icon='expand_more' if key in expanded else 'chevron_right',
                                      on_click=lambda k=key: toggle(k)).props(
                                'flat round dense size=xs').classes('lineage-fold')
                    else:
                        ui.icon('subdirectory_arrow_right', size='17px').classes('lineage-leaf')
                    label(('原始入库（来源目录推断）' if item['node_origin'] == 'inferred' else
                           item.get('current_step') or item['subset_name'] or '未命名步骤'),
                          'lineage-ellipsis text-xs font-medium').tooltip(
                        ('上游节点（检索上下文） · ' if is_context else '') +
                        (item['version'] or item['subset_name'] or ''))
            for field, _heading, fallback in state['visible_fields']:
                value = item['display_fields'].get(field, '')
                if not value and fallback:
                    value = item.get(fallback, '')
                with ui.element('td') as cell:
                    if state['edit_mode']:
                        label(value or '—', 'lineage-ellipsis text-xs cursor-text').tooltip(
                            '点击编辑 · ' + (value or '')).on(
                                'click', lambda i=item, f=field, c=cell: edit_cell(c, i, f))
                    else:
                        label(value or '—', 'lineage-ellipsis text-xs').tooltip(value or '')
        if search_mode or key in expanded:
            for child in descendants:
                table_node(child, depth + 1, children, group_items, dataset_name, visited,
                           search_mode=search_mode, matching_ids=matching_ids)

    def render_list():
        state['items'] = service.lineage_tree_items(user_id)
        result_holder.clear()
        all_items = state['items']
        query = (search_input.value or '').strip()
        items, matching_ids = lineage_search_with_ancestors(all_items, query)
        matched = sum(bool(item['matched_dataset_id']) for item in all_items)
        imported = sum(item['node_origin'] == 'excel' for item in all_items)
        inferred = sum(item['node_origin'] == 'inferred' for item in all_items)
        summary.text = (f'最近一次导入 {imported} 条 · 推断原始入库 {inferred} 条 · 当前共 {len(all_items)} 节点 · 已关联 {matched} 条' +
                        (f' · 检索命中 {len(matching_ids)} 条，连同上游显示 {len(items)} 条' if query else '')
                        if all_items else '尚未导入血缘 Excel')
        if not all_items or not items:
            with result_holder:
                with ui.column().classes('lineage-empty w-full'):
                    ui.icon('search_off' if all_items else 'table_view', size='34px').classes('text-slate-400')
                    label('没有匹配的节点' if all_items else '导入 Excel 后在这里生成可折叠的平铺血缘列表',
                          'text-sm font-semibold')
            return
        grouped: dict[str, list[dict]] = defaultdict(list)
        for item in items:
            grouped[item['dataset_name'] or '未命名数据集'].append(item)
        all_grouped: dict[str, list[dict]] = defaultdict(list)
        for item in all_items:
            all_grouped[item['dataset_name'] or '未命名数据集'].append(item)
        source_fields = list(dict.fromkeys(
            field for item in all_items for field in item['display_fields']
            if field and '质量分分布情况' not in field))
        if not source_fields:
            source_fields = list(dict.fromkeys(
                ['分类', '语言', '数据集名', '版本说明', '子数据集说明', '格式', '文件大小',
                 '保存路径', '上游来源目录'] +
                [field for item in all_items for field in item['details']]))
        state['source_fields'] = source_fields
        visible_fields = _table_fields(source_fields, bool(show_all_fields.value))
        state['visible_fields'] = visible_fields
        widths = [
            132,
            _table_column_width('平台关联', [item.get('matched_dataset_name') or '未关联'
                                            for item in all_items], minimum=120, maximum=175),
            _table_column_width('原始数据集 / 下游节点', [
                item.get('current_step') or item['subset_name'] or item['dataset_name']
                for item in all_items], minimum=180, maximum=225),
        ]
        for field, heading, fallback in visible_fields:
            values = [item['display_fields'].get(field) or item.get(fallback, '')
                      for item in all_items]
            is_path = fallback == 'storage_path' or '路径' in heading or '目录' in heading
            widths.append(_table_column_width(
                heading, values, minimum=100 if is_path else 82,
                maximum=280 if is_path else 215))
        group_names = list(grouped)
        page_count = max(1, (len(group_names) + 49) // 50)
        state['group_page'] = min(state['group_page'], page_count - 1)
        visible_names = group_names[state['group_page'] * 50:(state['group_page'] + 1) * 50]
        state['visible_group_names'] = visible_names
        state['initialized'] = True
        with result_holder:
            with ui.element('div').classes('lineage-table-wrap w-full'):
                with ui.element('table').classes('lineage-table').style(
                    f'width:{sum(widths)}px'):
                    with ui.element('colgroup'):
                        for width in widths:
                            ui.element('col').style(f'width:{width}px')
                    with ui.element('thead'):
                        with ui.element('tr'):
                            for heading in ['操作', '平台关联', '原始数据集 / 下游节点',
                                            *(title for _, title, _ in visible_fields)]:
                                with ui.element('th'):
                                    label(heading)
                                    ui.element('span').classes('lineage-col-resizer')
                    with ui.element('tbody'):
                        for dataset_name in visible_names:
                            rows = grouped[dataset_name]
                            group_key = ('group', dataset_name)
                            linked = sum(bool(row['matched_dataset_id']) for row in rows)
                            with ui.element('tr').classes('lineage-group-row'):
                                with ui.element('td'):
                                    ui.button('预览', icon='visibility',
                                              on_click=lambda records=all_grouped[dataset_name], name=dataset_name: show_preview(records, name)).props(
                                        'flat dense no-caps size=xs')
                                with ui.element('td'):
                                    label(f'已关联 {linked}/{len(rows)}', 'tiny soft')
                                with ui.element('td'):
                                    with ui.row().classes('items-center gap-1 flex-nowrap'):
                                        if query:
                                            ui.icon('expand_more', size='17px').classes('lineage-fold')
                                        else:
                                            ui.button(icon='expand_more' if group_key in expanded else 'chevron_right',
                                                      on_click=lambda k=group_key: toggle(k)).props(
                                                'flat round dense size=xs').classes('lineage-fold')
                                        label(dataset_name, 'lineage-ellipsis text-xs font-semibold').tooltip(dataset_name)
                                with ui.element('td').props(f'colspan={len(visible_fields)}'):
                                    label(f"{sum(row['node_origin'] != 'inferred' for row in rows)} 个处理节点 · {sum(row['node_origin'] == 'inferred' for row in rows)} 个推断入库", 'tiny soft')
                            if not query and group_key not in expanded:
                                continue
                            ids = {item['id'] for item in rows}
                            children: dict[int, list[dict]] = defaultdict(list)
                            roots = []
                            for item in rows:
                                if item['parent_item_id'] in ids and item['parent_item_id'] != item['id']:
                                    children[item['parent_item_id']].append(item)
                                else:
                                    roots.append(item)
                            reachable: set[int] = set()
                            def mark_reachable(node: dict):
                                if node['id'] in reachable:
                                    return
                                reachable.add(node['id'])
                                for child in children.get(node['id'], []):
                                    mark_reachable(child)
                            for root_item in roots:
                                mark_reachable(root_item)
                            roots.extend(item for item in rows if item['id'] not in reachable)
                            visited: set[int] = set()
                            for item in roots:
                                table_node(item, 1, children, all_grouped[dataset_name],
                                           dataset_name, visited, search_mode=bool(query),
                                           matching_ids=matching_ids)
            with ui.row().classes('w-full items-center justify-end gap-2'):
                if state['group_page'] > 0:
                    ui.button('上一页', on_click=lambda: change_group_page(-1)).props('flat dense no-caps')
                label(f"血缘组第 {state['group_page'] + 1:,}/{page_count:,} 页", 'tiny soft')
                if state['group_page'] + 1 < page_count:
                    ui.button('下一页', on_click=lambda: change_group_page(1)).props('flat dense no-caps')

    def change_group_page(delta: int):
        state['group_page'] += delta
        render_list()

    async def run_import(filename: str, raw: bytes | None = None,
                         server_file_path: str | None = None):
        events: Queue = Queue()
        progress_rows = {}
        import_dialog.open()
        reopen_progress.set_visibility(True)
        close_progress.disable()
        progress_list.clear()
        progress_summary.text = '正在读取 Excel…'

        def show_event(update: dict):
            if update['type'] == 'start':
                progress_list.clear()
                for row in update['rows']:
                    with progress_list:
                        with ui.row().classes('w-full items-start gap-2 border-b border-slate-100 py-2') as holder:
                            pass
                    progress_rows[row['key']] = {'holder': holder, 'meta': row,
                                                 'stage': 'pending', 'detail': '等待识别'}
                    show_row(row['key'])
            elif update['type'] == 'row' and update['key'] in progress_rows:
                entry = progress_rows[update['key']]
                entry['stage'] = update['stage']
                entry['detail'] = update['detail']
                show_row(update['key'])
            if progress_rows:
                done = sum(entry['stage'] in {'success', 'failed'} for entry in progress_rows.values())
                failed = sum(entry['stage'] == 'failed' for entry in progress_rows.values())
                progress_summary.text = f'已处理 {done}/{len(progress_rows)} 条 · 未关联 {failed} 条'

        def show_row(key: str):
            entry = progress_rows[key]
            row = entry['meta']
            holder = entry['holder']
            holder.clear()
            with holder:
                stage = entry['stage']
                if stage in {'normalizing', 'recognizing', 'matching'}:
                    ui.icon('sync', size='20px').classes('text-blue-600 animate-spin mt-1')
                elif stage == 'success':
                    ui.icon('check_circle', size='20px').classes('text-emerald-600 mt-1')
                elif stage == 'failed':
                    ui.icon('cancel', size='20px').classes('text-red-600 mt-1')
                else:
                    ui.icon('radio_button_unchecked', size='20px').classes('text-slate-400 mt-1')
                with ui.column().classes('flex-1 min-w-0 gap-0'):
                    line_range = (f"第 {row['row_numbers'][0]}–{row['row_numbers'][-1]} 行"
                                  if len(row['row_numbers']) > 1 else f"第 {row['row']} 行")
                    label(f"{row['sheet']} · {line_range} · {row['name'] or '未命名数据集'}",
                          'text-sm font-semibold')
                    if row['version']:
                        label(f"版本说明：{_short(row['version'], 180)}", 'tiny soft').tooltip(row['version'])
                    if row['subset']:
                        label(f"子数据集说明：{_short(row['subset'], 180)}", 'tiny soft').tooltip(row['subset'])
                    if row['storage_paths']:
                        label('保存路径：' + '；'.join(row['storage_paths']), 'tiny mono soft break-all')
                    if row['source_paths']:
                        label('上游来源目录：' + '；'.join(row['source_paths']), 'tiny mono soft break-all')
                    label(entry['detail'], 'tiny')
                    with ui.expansion('查看 Excel 全部字段', icon='list_alt', value=False).classes('w-full text-xs'):
                        field_lines = [f"第 {source['row_number']} 行 · {header}：{value}"
                                       for source in row['raw_rows'] for header, value in source['fields'].items()
                                       if value and '质量分分布情况' not in header]
                        label('\n'.join(field_lines) or '无其他字段', 'tiny whitespace-pre-wrap break-all')
                    if stage == 'failed' and entry.get('item'):
                        ui.button('人工补录关联', icon='edit',
                                  on_click=lambda i=entry['item']: edit_links(i)).props(
                            'flat dense no-caps color=negative size=sm')

        def refresh_progress():
            current = {(item['sheet_name'], item['row_number']): item
                       for item in service.lineage_items(user_id)}
            for key, entry in progress_rows.items():
                entry['item'] = current.get((entry['meta']['sheet'], entry['meta']['row']))
                if entry['item'] and entry['item']['matched_dataset_id']:
                    entry['stage'] = 'success'
                    entry['detail'] = '人工关联已完成' if entry['item']['match_method'] == 'manual' else entry['detail']
                show_row(key)
        state['refresh_progress'] = refresh_progress

        try:
            if use_llm.value and not lineage_group.value:
                raise ValueError('启用 LLM 识别时请选择 Endpoint Group')
            await asyncio.sleep(0)
            group_id = int(lineage_group.value) if use_llm.value else None
            if server_file_path is not None:
                task = asyncio.create_task(asyncio.to_thread(
                    service.import_lineage_server_file, user_id, server_file_path,
                    group_id, events.put))
            else:
                task = asyncio.create_task(asyncio.to_thread(
                    service.import_lineage, user_id, filename, raw or b'', group_id, events.put))
            while not task.done() or not events.empty():
                try:
                    while True:
                        show_event(events.get_nowait())
                except Empty:
                    pass
                if not task.done():
                    await asyncio.sleep(0.08)
            report = await task
            expanded.clear()
            state['initialized'] = False
            render_list()
            refresh_progress()
            llm_note = (f"；LLM 格式化 {report['llm_normalized']} 条，处理 {report['llm_resolved']} 条前置关系"
                        if report['llm_used'] else '；未使用 LLM')
            if report['llm_failures']:
                llm_note += f"，{len(report['llm_failures'])} 个工作表回退到规则"
            progress_summary.text = f"识别完成 · {report['rows']} 条 · 关联 {report['matched']} 条 · 未关联 {report['unmatched']} 条{llm_note}"
            ui.notify(f"导入 {report['rows']} 条；关联 {report['matched']} 条，未关联 {report['unmatched']} 条{llm_note}",
                      type='positive' if not report['unmatched'] else 'warning', timeout=7000)
        except Exception as exc:
            for key, entry in progress_rows.items():
                entry['stage'] = 'failed'
                entry['detail'] = f'导入中断：{exc}'
                show_row(key)
            progress_summary.text = f'导入失败：{exc}'
            ui.notify(str(exc), type='negative', timeout=8000)
        finally:
            close_progress.enable()

    async def import_file(event):
        raw = await event.file.read()
        filename = getattr(event.file, 'name', '') or 'lineage.xlsx'
        await run_import(filename, raw=raw)

    async def import_server_file():
        path = str(server_path.value or '').strip()
        if not path:
            ui.notify('请填写服务器 Excel 文件路径', type='warning')
            return
        server_import_dialog.close()
        await run_import(Path(path).name or 'lineage.xlsx', server_file_path=path)

    def rematch():
        try:
            report = service.rematch_lineage(user_id)
            render_list()
            ui.notify(f"重新关联完成：{report['matched']}/{report['rows']} 条")
        except Exception as exc:
            ui.notify(str(exc), type='negative')

    import_button.on_click(lambda: uploader.run_method('pickFiles'))
    server_import_button.on_click(server_import_dialog.open)
    server_confirm.on_click(import_server_file)
    reopen_progress.on_click(import_dialog.open)
    def set_all(opened: bool):
        expanded.clear()
        if opened:
            expanded.update(('group', name) for name in state.get('visible_group_names', []))
        render_list()

    def expand_all_levels():
        items = state['items']
        expanded.update(('group', item['dataset_name'] or '未命名数据集') for item in items)
        expanded.update(('item', item['id']) for item in items)
        render_list()

    expand_button.on_click(lambda: set_all(True))
    expand_all_button.on_click(expand_all_levels)
    collapse_button.on_click(lambda: set_all(False))
    edit_toggle.on_value_change(lambda event: (state.__setitem__('edit_mode', bool(event.value)), render_list()))
    show_all_fields.on_value_change(lambda _: render_list())
    def search_changed():
        state['group_page'] = 0
        render_list()

    search_input.on_value_change(lambda _: search_changed())
    rematch_button.on_click(rematch)
    render_list()
    return root
