"""Manual dataset editor embedded at the bottom of recognition/registration."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from nicegui import app, ui

from .manual_datasets import (build_manual_ai_draft, delete_manual_dataset,
                              delete_registered_dataset, delete_registered_datasets,
                              registered_datasets_under_directory, save_manual_dataset,
                              search_registered_datasets, update_registered_dataset_info)
from .metadata_schema import load_metadata_spec
from .ui_common import has_management_access, label


def manual_dataset_section(service, user_id: int) -> None:
    schema, _ = load_metadata_spec(service.config)
    groups = {item['id']: item['name'] for item in service.endpoint_groups(user_id)}
    default_group = service.settings(user_id)['metadata_llm_group_id']
    pending = app.storage.user.pop('manual_dataset_prefill', None)

    ui.element('div').props('id=manual-dataset')
    label('手动注册数据集', 'text-xl font-semibold mt-9')
    label('手动条目与自动识别的数据集共同参与探索和统计；目录探测有上限，不会递归统计整个 NFS 目录。', 'tiny soft')
    with ui.column().classes('surface w-full p-5 mt-4 gap-3'):
        with ui.row().classes('w-full items-center justify-between'):
            count_label = label('', 'tiny soft')
            with ui.row().classes('items-center gap-2'):
                ui.button('新增数据集', icon='add', on_click=lambda: open_editor()).props('color=primary no-caps')
                ui.button('更新数据集元信息', icon='edit_note',
                          on_click=lambda: open_update_picker()).props('outline no-caps color=primary')
                ui.button('删除数据集', icon='delete_outline', on_click=lambda: open_delete_picker()).props(
                    'outline no-caps color=negative')
        listing = ui.column().classes('w-full gap-2')
        page = {'index': 0}
        page_size = 50
        with ui.row().classes('w-full items-center justify-end gap-2'):
            previous_button = ui.button('上一页').props('flat dense no-caps')
            page_label = label('', 'tiny soft')
            next_button = ui.button('下一页').props('flat dense no-caps')

        def render_list() -> None:
            listing.clear()
            total = service.db.one("SELECT COUNT(*) AS n FROM datasets WHERE user_id=? AND discovery_source='manual'",
                                   (user_id,))['n']
            page_count = max(1, (total + page_size - 1) // page_size)
            page['index'] = min(page['index'], page_count - 1)
            rows = [dict(row) for row in service.db.all('''SELECT * FROM datasets
                WHERE user_id=? AND discovery_source='manual' ORDER BY path LIMIT ? OFFSET ?''',
                (user_id, page_size, page['index'] * page_size))]
            count_label.text = f'手动添加 {total:,} 个数据集'
            page_label.text = f'第 {page["index"] + 1:,}/{page_count:,} 页'
            previous_button.disable() if page['index'] == 0 else previous_button.enable()
            next_button.disable() if page['index'] + 1 >= page_count else next_button.enable()
            with listing:
                if not rows:
                    label('尚未手动添加数据集', 'tiny soft')
                for row in rows:
                    with ui.row().classes('w-full items-center gap-3 border-b border-slate-100 py-2'):
                        ui.icon('folder_special').classes('text-blue-600')
                        with ui.column().classes('flex-1 min-w-0 gap-0'):
                            label(f"{row['name']} · L{row['level']}", 'font-medium truncate')
                            label(row['path'], 'tiny soft mono truncate').tooltip(row['path'])
                        ui.button('编辑', icon='edit', on_click=lambda r=row: open_editor(r)).props('flat dense no-caps')
                        ui.button('删除', icon='delete_outline', on_click=lambda r=row: confirm_delete(r)).props(
                            'flat dense no-caps color=negative')

        def change_page(delta: int):
            page['index'] += delta
            render_list()

        previous_button.on_click(lambda: change_page(-1))
        next_button.on_click(lambda: change_page(1))

        def confirm_delete(row: dict, *, manual_only: bool = True) -> None:
            with ui.dialog() as dialog, ui.card().classes('w-[min(560px,92vw)] gap-3'):
                label('删除数据集？', 'section-title')
                label(f"{row['name']} · {row['path']}", 'tiny mono break-all')
                label('会删除平台中的注册条目及其标签、识别记录等关联信息；磁盘文件和子数据集不会删除。自动识别的数据集重新扫描后可能再次出现。',
                      'tiny soft')

                def do_delete():
                    try:
                        (delete_manual_dataset if manual_only else delete_registered_dataset)(
                            service, user_id, row['id'],
                            management_access=has_management_access())
                        dialog.close()
                        render_list()
                        ui.notify('数据集注册记录已删除')
                    except Exception as exc:
                        ui.notify(str(exc), type='negative')

                with ui.row().classes('w-full justify-end'):
                    ui.button('取消', on_click=dialog.close).props('flat')
                    ui.button('确认删除', on_click=do_delete).props('color=negative')
            dialog.open()

        def open_delete_picker() -> None:
            def find_rows(needle: str = '') -> list[dict]:
                pattern = f"%{needle.strip()}%"
                return [dict(row) for row in service.db.all('''
                    SELECT id,name,path,discovery_source FROM datasets
                    WHERE user_id=? AND status='active'
                      AND (name LIKE ? OR name_zh LIKE ? OR path LIKE ?)
                    ORDER BY name,path LIMIT 100''', (user_id, pattern, pattern, pattern))]

            rows = find_rows()
            chosen: dict[int, str] = {}

            def options_for(found: list[dict]) -> dict:
                return {row['id']: f"{row['name']} · {'手动' if row['discovery_source'] == 'manual' else '自动'} · {row['path']}"
                        for row in found}

            with ui.dialog() as dialog, ui.card().classes('w-[min(650px,92vw)] gap-3'):
                label('删除数据集', 'section-title')
                label('多选数据集，或输入父目录以匹配该目录及其所有下级数据集；仅删除平台注册信息，不删除磁盘文件。', 'tiny soft')
                with ui.row().classes('w-full items-center gap-2'):
                    search_input = ui.input('搜索数据集名称或路径').props('outlined dense').classes('flex-1')
                    search_button = ui.button('搜索').props('outline dense no-caps')
                label('每次最多显示 100 个匹配数据集。', 'tiny soft')
                if not rows:
                    label('当前没有可删除的数据集。', 'tiny soft')
                target = ui.select(options_for(rows), label='选择数据集（可多选）',
                                   multiple=True, value=[]).props('outlined use-chips clearable').classes('w-full')
                directory = ui.input('按父目录删除（绝对路径，可选）').props('outlined clearable').classes('w-full mono')
                selected_count = label('已选 0 个数据集', 'tiny soft')

                def remember_selection():
                    current = set(target.value or [])
                    for row in rows:
                        if row['id'] in current:
                            chosen[row['id']] = row['path']
                        else:
                            chosen.pop(row['id'], None)
                    selected_count.text = f'已选 {len(chosen):,} 个数据集'

                target.on_value_change(lambda _: remember_selection())

                def search_datasets():
                    nonlocal rows
                    remember_selection()
                    rows = find_rows(search_input.value or '')
                    target.options = options_for(rows)
                    target.value = [item['id'] for item in rows if item['id'] in chosen]
                    target.update()

                search_button.on_click(search_datasets)

                async def choose_target():
                    remember_selection()
                    try:
                        matched = (await asyncio.to_thread(
                            registered_datasets_under_directory, service, user_id, directory.value)
                                   if (directory.value or '').strip() else [])
                    except Exception as exc:
                        ui.notify(str(exc), type='negative')
                        return
                    ids = set(chosen) | {item['id'] for item in matched}
                    if not ids:
                        ui.notify('请先选择数据集或填写命中数据集的父目录', type='warning')
                        return
                    dialog.close()
                    with ui.dialog() as confirm, ui.card().classes('w-[min(650px,92vw)] gap-3'):
                        label('确认批量删除注册？', 'section-title')
                        label(f'共命中 {len(ids):,} 个数据集；其中父目录命中 {len(matched):,} 个。', 'tiny soft')
                        if directory.value:
                            label(f'父目录：{directory.value}', 'tiny mono break-all')
                        label('仅删除平台注册和关联信息，不删除磁盘文件；自动识别的数据集重新扫描后可能再次出现。', 'tiny soft')
                        with ui.scroll_area().classes('w-full max-h-40'):
                            for item in matched[:20]:
                                label(item['path'], 'tiny mono break-all')
                            if len(matched) > 20:
                                label(f'还有 {len(matched) - 20:,} 个命中路径未在此列出', 'tiny soft')

                        async def do_delete():
                            try:
                                count = await asyncio.to_thread(
                                    delete_registered_datasets, service, user_id, sorted(ids),
                                    management_access=has_management_access())
                                confirm.close()
                                render_list()
                                ui.notify(f'已删除 {count:,} 条数据集注册', type='positive')
                            except Exception as exc:
                                ui.notify(str(exc), type='negative', timeout=8000)

                        with ui.row().classes('w-full justify-end gap-2'):
                            ui.button('取消', on_click=confirm.close).props('flat')
                            ui.button('确认删除注册', on_click=do_delete).props('color=negative')
                    confirm.open()

                with ui.row().classes('w-full justify-end gap-2'):
                    ui.button('取消', on_click=dialog.close).props('flat no-caps')
                    ui.button('下一步', icon='arrow_forward', on_click=choose_target).props(
                        'color=negative no-caps')
            dialog.open()

        def open_update_picker() -> None:
            rows: list[dict] = []

            def options_for(found: list[dict]) -> dict:
                return {row['id']: (
                    f"{row['name']} · L{row['level']} · "
                    f"{'手动' if row['discovery_source'] == 'manual' else '自动'} · "
                    f"{'有效' if row['status'] == 'active' else '路径失效'} · {row['path']}")
                    for row in found}

            with ui.dialog() as dialog, ui.card().classes(
                    'w-[min(850px,94vw)] max-h-[94vh] overflow-auto gap-3'):
                label('更新数据集元信息', 'section-title')
                label('搜索当前账号中的手动或自动识别数据集，可修改路径、显示名称、中文名称和介绍。'
                      '修改路径时会重新校验数据根目录和 L1–L4 层级，并同步目录 Group 中的引用。',
                      'tiny soft')
                with ui.row().classes('w-full items-center gap-2'):
                    search_input = ui.input('搜索数据集名称、中文名称或路径').props(
                        'outlined dense').classes('flex-1')
                    search_button = ui.button('搜索', icon='search').props('outline dense no-caps')
                label('每次最多显示 100 个匹配数据集；路径失效的数据集也可以搜索并修正。', 'tiny soft')
                target = ui.select({}, label='选择数据集', with_input=True).props(
                    'outlined clearable').classes('w-full')
                path_input = ui.input('数据集绝对路径 *').props('outlined').classes('w-full mono')
                name_input = ui.input('数据集名称 *').props('outlined').classes('w-full')
                name_zh_input = ui.input('中文名称').props('outlined').classes('w-full')
                description_input = ui.textarea('智能介绍 / 自定义介绍').props(
                    'outlined autogrow').classes('w-full')
                selected_note = label('请先搜索并选择一个数据集', 'tiny soft')
                save_button = None

                def selected_row() -> dict | None:
                    return next((row for row in rows if row['id'] == target.value), None)

                def fill_selected():
                    row = selected_row()
                    if not row:
                        if save_button:
                            save_button.disable()
                        selected_note.text = '请先搜索并选择一个数据集'
                        return
                    path_input.value = row['path']
                    name_input.value = row['name']
                    name_zh_input.value = row.get('name_zh') or ''
                    description_input.value = row.get('description') or ''
                    selected_note.text = (
                        f"数据集 #{row['id']} · L{row['level']} · "
                        f"{'手动注册' if row['discovery_source'] == 'manual' else '自动识别'}")
                    if save_button:
                        save_button.enable()

                target.on_value_change(lambda _: fill_selected())

                async def search_datasets():
                    nonlocal rows
                    search_button.disable()
                    try:
                        rows = await asyncio.to_thread(
                            search_registered_datasets, service, user_id, search_input.value or '')
                        target.options = options_for(rows)
                        target.value = None
                        target.update()
                        fill_selected()
                        if not rows:
                            ui.notify('没有找到匹配的数据集', type='warning')
                    except Exception as exc:
                        ui.notify(str(exc), type='negative')
                    finally:
                        search_button.enable()

                search_button.on_click(search_datasets)

                async def save_update():
                    row = selected_row()
                    if not row:
                        ui.notify('请先选择一个数据集', type='warning')
                        return
                    save_button.disable()
                    try:
                        await asyncio.to_thread(
                            update_registered_dataset_info, service, user_id,
                            dataset_id=row['id'], path=path_input.value or '',
                            name=name_input.value or '', name_zh=name_zh_input.value or '',
                            description=description_input.value or '',
                            management_access=has_management_access())
                        dialog.close()
                        render_list()
                        ui.notify('数据集元信息已更新', type='positive')
                    except Exception as exc:
                        ui.notify(str(exc), type='negative', timeout=8000)
                    finally:
                        save_button.enable()

                with ui.row().classes('w-full justify-end'):
                    ui.button('取消', on_click=dialog.close).props('flat no-caps')
                    save_button = ui.button('保存更新', icon='save', on_click=save_update).props(
                        'color=primary no-caps')
                    save_button.disable()
            dialog.open()

        def open_editor(row: dict | None = None, initial: dict | None = None) -> None:
            current_tags = json.loads(row['tags_json'] or '{}') if row else {}
            ai_details = {'value': None, 'snapshot': None}
            controls = {}
            with ui.dialog() as dialog, ui.card().classes('w-[min(1100px,96vw)] max-h-[94vh] p-0'):
                with ui.column().classes('w-full p-5 gap-4 overflow-auto'):
                    with ui.row().classes('w-full items-center justify-between'):
                        label('编辑手动数据集' if row else '新增手动数据集', 'text-xl font-semibold')
                        ui.button(icon='close', on_click=dialog.close).props('flat round dense')
                    label('等级自动确定：L1 仅限数据根目录的一级子目录；更深目录接到最近的已注册上游，'
                          '逐级升为 L2–L4。L4 必须是只有数据文件的叶子目录，不能再注册子集。', 'tiny soft')
                    path = ui.input('绝对路径 *', value=row['path'] if row else (initial or {}).get('path', '')).props('outlined').classes('w-full mono')
                    name = ui.input('数据集名称 *', value=row['name'] if row else (initial or {}).get('name', '')).props('outlined').classes('w-full')
                    description = ui.textarea('智能介绍 / 自定义介绍', value=row['description'] if row else '').props(
                        'outlined autogrow').classes('w-full')
                    with ui.row().classes('w-full items-end gap-2'):
                        group = ui.select(groups, value=default_group, label='AI Endpoint Group').props(
                            'outlined dense clearable').classes('w-72')
                        build_button = ui.button('AI 构建元数据', icon='auto_awesome').props('outline no-caps')
                        busy = ui.spinner(size='sm')
                        busy.set_visibility(False)
                    label('AI 只生成当前表单草稿；检查并点击“保存”后才写入数据集。', 'tiny soft')
                    label('标签信息', 'section-title mt-2')
                    label('可多选。开放维度请每行填写一个标签；文件格式由目录探测自动生成。', 'tiny soft')
                    with ui.grid(columns=2).classes('w-full gap-3'):
                        for key, spec in schema['dimensions'].items():
                            if spec['type'] == 'deterministic':
                                continue
                            if spec['type'] == 'enum':
                                control = ui.select(spec['values'], value=current_tags.get(key) or [],
                                                    label=spec['label'], multiple=True).props(
                                    'outlined dense use-chips').classes('w-full')
                            else:
                                control = ui.textarea(spec['label'], value='\n'.join(current_tags.get(key) or [])).props(
                                    'outlined dense rows=2').classes('w-full')
                            controls[key] = control

                    async def build_ai():
                        if not path.value or not group.value:
                            ui.notify('请先填写绝对路径并选择 Endpoint Group', type='warning')
                            return
                        build_button.disable()
                        busy.set_visibility(True)
                        try:
                            result = await asyncio.to_thread(build_manual_ai_draft, service, user_id,
                                                             path.value, name.value or Path(path.value).name,
                                                             group.value, row['id'] if row else None)
                            description.value = result['description']
                            for key, control in controls.items():
                                spec = schema['dimensions'][key]
                                values = result['tags'].get(key) or []
                                control.value = values if spec['type'] == 'enum' else '\n'.join(values)
                            ai_details['value'] = result['details']
                            ai_details['snapshot'] = (path.value, description.value,
                                {key: control.value for key, control in controls.items()})
                            ui.notify('AI 草稿已填入，请检查后保存', type='positive')
                        except Exception as exc:
                            ui.notify(str(exc), type='negative', timeout=8000)
                        finally:
                            busy.set_visibility(False)
                            build_button.enable()

                    build_button.on_click(build_ai)

                    def save():
                        tags = {}
                        for key, control in controls.items():
                            spec = schema['dimensions'][key]
                            tags[key] = (control.value or []) if spec['type'] == 'enum' else [
                                part.strip() for part in (control.value or '').replace(',', '\n').splitlines() if part.strip()]
                        try:
                            snapshot = ai_details['snapshot']
                            unchanged_ai = bool(snapshot and snapshot[0] == path.value and
                                snapshot[1] == description.value and
                                snapshot[2] == {key: control.value for key, control in controls.items()})
                            save_manual_dataset(service, user_id, dataset_id=row['id'] if row else None,
                                                path=path.value or '', name=name.value or '',
                                                description=description.value or '', tags=tags,
                                                ai_meta=ai_details['value'] if unchanged_ai else None,
                                                management_access=has_management_access())
                            dialog.close()
                            render_list()
                            ui.notify('手动数据集已保存', type='positive')
                        except Exception as exc:
                            ui.notify(str(exc), type='negative', timeout=7000)

                    with ui.row().classes('w-full justify-end gap-2 sticky bottom-0 bg-white py-2'):
                        ui.button('取消', on_click=dialog.close).props('flat no-caps')
                        ui.button('保存', icon='save', on_click=save).props('color=primary no-caps')
            dialog.open()

        render_list()
        if isinstance(pending, dict):
            ui.timer(0.05, lambda: open_editor(initial=pending), once=True)
