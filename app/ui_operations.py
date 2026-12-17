"""Per-user endpoint group configuration."""

from __future__ import annotations

import asyncio

from nicegui import ui

from .llm_groups import parse_endpoints
from .services import PlatformService
from .ui_common import label, shell


def _error(exc: Exception):
    ui.notify(str(exc), type='negative', timeout=6000)


async def _test_one_endpoint(service: PlatformService, uid: int, group_id: int,
                             url: str, semaphore: asyncio.Semaphore,
                             timeout_seconds: float = 60) -> tuple[str, str]:
    async with semaphore:
        try:
            response = await asyncio.wait_for(
                asyncio.to_thread(service.test_endpoint, uid, group_id, url),
                timeout=timeout_seconds)
            return url, f'可用 · {response}'
        except asyncio.TimeoutError:
            return url, f'失败 · 单个请求等待超过 {timeout_seconds:g} 秒'
        except Exception as exc:
            return url, f'失败 · {exc}'


def configuration_page(service: PlatformService):
    user, main = shell(service, '/configuration', '配置', '按用户管理 LLM Endpoint Group；组内接口轮询并可逐个测试。')
    if not user:
        return
    uid = user['id']
    groups = service.endpoint_groups(uid)
    by_id = {item['id']: item for item in groups}
    endpoint_inputs = []
    bulk_input = None
    client = ui.context.client
    active_test_tasks: set[asyncio.Task] = set()

    def cancel_active_tests():
        for task in tuple(active_test_tasks):
            task.cancel()

    client.on_delete(cancel_active_tests)

    with main:
        with ui.column().classes('surface w-full max-w-[980px] p-5 mt-6 gap-3'):
            with ui.tabs().classes('w-full') as system_tabs:
                system1_tab = ui.tab('System1 · 决策模型接口')
                system2_tab = ui.tab('System2 · 传统对话聊天接口')
            label('历史 Endpoint Group 自动归入 System2；切换标签只显示该类型的 Group。', 'tiny soft')

            def current_type():
                return ('system1' if system_tabs.value in (system1_tab, system1_tab.name)
                        else 'system2')

            def group_options():
                return {item['id']: item['name'] for item in groups
                        if item.get('system_type', 'system2') == current_type()}

            with ui.row().classes('w-full items-center gap-2'):
                label('Endpoint Group', 'section-title flex-1')
                ui.button('新建 Group', icon='add', on_click=lambda: new_group()).props('outline dense no-caps')
            group_select = ui.select({g['id']: g['name'] for g in groups
                                      if g.get('system_type', 'system2') == 'system2'},
                                     value=next((g['id'] for g in groups
                                                 if g.get('system_type', 'system2') == 'system2'), None),
                                     label='选择 Group').props('outlined dense').classes('w-72')
            name = ui.input('Group 名称').props('outlined dense').classes('w-full')
            model = ui.input('模型名称').props('outlined dense').classes('w-full')
            key = ui.input('API Key（如无需鉴权可留空）', password=True, password_toggle_button=True).props('outlined dense').classes('w-full')
            disable_thinking = ui.checkbox('关闭推理模式（仅适用于支持 enable_thinking 的接口）')
            label('Endpoints', 'section-title mt-3')
            label('可逐条编辑，或粘贴 endpoints: YAML 列表／每行一个 URL。请求地址可直接写到 /v1/chat/completions。', 'tiny soft')
            endpoints_holder = ui.column().classes('w-full gap-2')

            def render_endpoints(values: list[str]):
                nonlocal bulk_input
                endpoint_inputs.clear()
                endpoints_holder.clear()
                bulk_input = None
                with endpoints_holder:
                    if len(values) > 100:
                        label(f'共 {len(values)} 个地址；大组使用逐行文本编辑，保存时会校验并去重。', 'tiny soft')
                        bulk_input = ui.textarea(value='\n'.join(values)).props('outlined rows=12').classes('w-full mono')
                    else:
                        for url in values:
                            with ui.row().classes('w-full items-center gap-2'):
                                control = ui.input(value=url, placeholder='http://host:8000/v1/chat/completions').props('outlined dense').classes('flex-1 mono')
                                endpoint_inputs.append(control)
                                ui.button(icon='close', on_click=lambda c=control: remove_endpoint(c)).props('flat round dense')
                    if not values:
                        label('列表为空，请添加或粘贴 Endpoint。', 'tiny soft')

            def current_endpoints():
                if bulk_input is not None:
                    return parse_endpoints(bulk_input.value or '')
                return [str(control.value or '').strip() for control in endpoint_inputs if str(control.value or '').strip()]

            def remove_endpoint(control):
                render_endpoints([url for item in endpoint_inputs if item is not control
                                  if (url := str(item.value or '').strip())])

            def add_endpoint():
                if bulk_input is not None:
                    bulk_input.value = (bulk_input.value or '').rstrip() + '\n'
                    return
                render_endpoints(current_endpoints() + [''])

            def load_group():
                group = by_id.get(group_select.value)
                name.value = group['name'] if group else ''
                model.value = group['model'] if group else ''
                key.value = group['api_key'] if group else ''
                disable_thinking.value = bool(group['disable_thinking']) if group else False
                render_endpoints(group['endpoints'] if group else [''])

            def new_group():
                group_select.value = None
                load_group()

            def switch_system():
                options = group_options()
                group_select.options = options
                group_select.value = next(iter(options), None)
                group_select.update()
                load_group()

            group_select.on_value_change(lambda _: load_group())
            system_tabs.on_value_change(lambda _: switch_system())
            load_group()

            with ui.dialog() as paste_dialog, ui.card().classes('w-[min(720px,94vw)] gap-3'):
                label('批量粘贴 Endpoints', 'section-title')
                paste_input = ui.textarea(placeholder='endpoints:\n  - "http://host:8000/v1/chat/completions"').props('outlined').classes('w-full h-56 mono')

                def apply_paste():
                    try:
                        urls = parse_endpoints(paste_input.value or '')
                        render_endpoints(urls)
                        paste_dialog.close()
                        ui.notify(f'已识别 {len(urls)} 个地址，请保存 Group')
                    except Exception as exc:
                        _error(exc)

                with ui.row().classes('w-full justify-end'):
                    ui.button('取消', on_click=paste_dialog.close).props('flat')
                    ui.button('识别并填入', on_click=apply_paste).props('color=primary')

            with ui.row().classes('gap-2 flex-wrap'):
                ui.button('添加一行', icon='add', on_click=add_endpoint).props('outline dense no-caps')
                ui.button('粘贴列表', icon='content_paste', on_click=paste_dialog.open).props('outline dense no-caps')
                ui.button('一键清空', icon='delete_sweep', on_click=lambda: render_endpoints([])).props('flat dense no-caps')

            def save_group():
                nonlocal groups, by_id
                try:
                    group_id = service.save_endpoint_group(uid, name.value or '', model.value or '',
                                                           key.value or '', current_endpoints(), group_select.value,
                                                           disable_thinking=disable_thinking.value,
                                                           system_type=current_type())
                    groups = service.endpoint_groups(uid)
                    by_id = {item['id']: item for item in groups}
                    group_select.options = group_options()
                    group_select.value = group_id
                    group_select.update()
                    ui.notify('Group 已保存')
                except Exception as exc:
                    _error(exc)

            test_holder = ui.column().classes('w-full gap-1')
            testing = False

            async def test_all():
                nonlocal testing
                if testing or client.is_deleted:
                    return
                group_id = group_select.value
                if not group_id:
                    ui.notify('请先保存 Group', type='warning')
                    return
                group = by_id.get(group_id)
                if not group:
                    return
                testing = True
                test_button.disable()
                test_holder.clear()
                with test_holder:
                    progress = label(f'正在测试：0/{len(group["endpoints"])}', 'tiny soft')
                semaphore = asyncio.Semaphore(5)
                tasks = [asyncio.create_task(_test_one_endpoint(service, uid, group_id, url, semaphore))
                         for url in group['endpoints']]
                active_test_tasks.update(tasks)
                try:
                    for completed, future in enumerate(asyncio.as_completed(tasks), 1):
                        url, result = await future
                        if client.is_deleted:
                            break
                        progress.text = f'正在测试：{completed}/{len(tasks)}'
                        with test_holder:
                            with ui.row().classes('w-full items-center gap-2'):
                                label(url, 'mono flex-1 path-clip').tooltip(url)
                                label(result, 'tiny text-green-700' if result.startswith('可用') else 'tiny text-red-600')
                    if not client.is_deleted:
                        progress.text = f'测试完成：{len(tasks)} 个 Endpoint'
                finally:
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    active_test_tasks.difference_update(tasks)
                    testing = False
                    if not client.is_deleted:
                        test_button.enable()

            with ui.row().classes('gap-2 flex-wrap mt-2'):
                ui.button('保存 Group', icon='save', on_click=save_group).props('color=primary no-caps')
                test_button = ui.button('批量测试', icon='fact_check', on_click=test_all).props('outline no-caps')
                with ui.dialog() as delete_dialog, ui.card().classes('w-[min(440px,90vw)] gap-3'):
                    label('删除 Endpoint Group？', 'section-title')
                    label('删除后，使用该组的路径扫描和元数据生成设置会取消选中；已有扫描结果不受影响。', 'soft text-sm')

                    def delete_group():
                        nonlocal groups, by_id
                        if group_select.value:
                            service.delete_endpoint_group(uid, group_select.value)
                        groups = service.endpoint_groups(uid)
                        by_id = {item['id']: item for item in groups}
                        group_select.options = group_options()
                        group_select.value = next(iter(group_select.options), None)
                        group_select.update()
                        load_group()
                        delete_dialog.close()
                        ui.notify('Group 已删除')

                    with ui.row().classes('w-full justify-end'):
                        ui.button('取消', on_click=delete_dialog.close).props('flat')
                        ui.button('确认删除', on_click=delete_group).props('color=negative')
                ui.button('删除 Group', icon='delete_outline', on_click=lambda: delete_dialog.open()
                          if group_select.value else ui.notify('请先选择 Group', type='warning')).props('flat no-caps color=negative')
            with test_holder:
                label('测试会对组内每个地址分别发送一条简短请求；单项最多等待 60 秒，整批不设截止时间。', 'tiny soft')
