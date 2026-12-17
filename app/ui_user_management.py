"""Administrator-only account overview and credential maintenance."""

from __future__ import annotations

import asyncio

from nicegui import app, ui

from .services import PlatformService
from .ui_common import has_management_access, label, logout, shell


def user_management_page(service: PlatformService) -> None:
    user, main = shell(service, '/user-management', '用户管理',
                       '管理账号凭证与根路径可见性。')
    if not user:
        return
    requester_id = user['id']
    state = {'page': 1, 'target_id': None, 'root_target_id': None}

    def credentials() -> tuple[int, int, bool]:
        return (requester_id, app.storage.user.get('auth_version'),
                has_management_access())

    with main:
        with ui.column().classes('surface w-full max-w-[1100px] p-5 mt-6 gap-4'):
            with ui.row().classes('w-full items-center justify-between gap-3'):
                label('平台用户', 'section-title')
                count_label = label('', 'soft text-xs')
            label('密码不可查看；重置后会生成新的加盐哈希。修改用户名或密码后，该账号原有会话需要重新登录。',
                  'tiny soft')
            with ui.row().classes('w-full items-center gap-2'):
                search = ui.input('搜索用户名', placeholder='输入用户名片段').props(
                    'outlined dense clearable').classes('w-72 max-w-full')
                ui.button('查询', icon='search', on_click=lambda: search_users()).props(
                    'outline dense no-caps')
            rows_holder = ui.column().classes('w-full gap-2')
            footer = ui.row().classes('w-full items-center justify-end gap-2')

            with ui.dialog() as editor, ui.card().classes('w-[min(520px,94vw)] gap-3 p-5'):
                title = label('编辑账号', 'section-title')
                username = ui.input('用户名').props('outlined dense').classes('w-full')
                password = ui.input('新密码（留空则不修改）', password=True).props(
                    'outlined dense').classes('w-full')
                confirmation = ui.input('再次输入新密码', password=True).props(
                    'outlined dense').classes('w-full')
                label('新密码至少 8 位；当前密码不会显示，也不会发送到此页面。', 'tiny soft')
                with ui.row().classes('w-full justify-end gap-2'):
                    ui.button('取消', on_click=editor.close).props('flat no-caps')
                    save_button = ui.button('保存修改', icon='save').props(
                        'color=primary no-caps')

            with ui.dialog() as root_editor, ui.card().classes('w-[min(720px,94vw)] gap-3 p-5'):
                root_title = label('根路径可见性', 'section-title')
                label('每行一个绝对目录。只列在这里的路径及其子目录可见、可扫描；留空表示无数据访问权限。',
                      'tiny soft')
                root_paths = ui.textarea('授权根路径').props('outlined rows=10').classes('w-full mono')
                with ui.row().classes('w-full justify-end gap-2'):
                    ui.button('取消', on_click=root_editor.close).props('flat no-caps')
                    save_roots_button = ui.button('保存权限', icon='verified_user').props(
                        'color=primary no-caps')

            def edit(item: dict) -> None:
                state['target_id'] = item['id']
                title.set_text(f'编辑账号 · {item["username"]}')
                username.value = item['username']
                password.value = ''
                confirmation.value = ''
                editor.open()

            async def save() -> None:
                if not state['target_id']:
                    return
                if password.value != confirmation.value:
                    ui.notify('两次输入的新密码不一致', type='negative')
                    return
                save_button.disable()
                try:
                    admin_id, version, authorized = credentials()
                    result = await asyncio.to_thread(
                        service.update_managed_user, admin_id, version, state['target_id'],
                        username=username.value or '', password=password.value or '',
                        management_access=authorized)
                    editor.close()
                    password.value = ''
                    confirmation.value = ''
                    if result['id'] == requester_id:
                        logout()
                        return
                    ui.notify('账号信息已更新；该用户需重新登录', type='positive')
                    render()
                except (ValueError, PermissionError) as exc:
                    ui.notify(str(exc), type='negative', timeout=6000)
                finally:
                    save_button.enable()

            save_button.on('click', save)

            def edit_roots(item: dict) -> None:
                state['root_target_id'] = item['id']
                try:
                    admin_id, version, authorized = credentials()
                    roots = service.managed_root_permissions(
                        admin_id, version, item['id'], management_access=authorized)
                except (ValueError, PermissionError) as exc:
                    ui.notify(str(exc), type='negative')
                    return
                root_title.set_text(f'根路径可见性 · {item["username"]}')
                root_paths.value = '\n'.join(roots)
                root_editor.open()

            async def save_roots() -> None:
                if not state['root_target_id']:
                    return
                entries = [line.strip() for line in (root_paths.value or '').splitlines() if line.strip()]
                save_roots_button.disable()
                try:
                    admin_id, version, authorized = credentials()
                    await asyncio.to_thread(
                        service.set_managed_root_permissions, admin_id, version,
                        state['root_target_id'], entries, management_access=authorized)
                    root_editor.close()
                    ui.notify('根路径权限已更新', type='positive')
                    render()
                except (ValueError, PermissionError) as exc:
                    ui.notify(str(exc), type='negative', timeout=6000)
                finally:
                    save_roots_button.enable()

            save_roots_button.on('click', save_roots)

            def search_users() -> None:
                state['page'] = 1
                render()

            def change_page(delta: int) -> None:
                state['page'] += delta
                render()

            def render() -> None:
                try:
                    admin_id, version, authorized = credentials()
                    listing = service.managed_users(admin_id, version,
                                                    management_access=authorized,
                                                    query=search.value or '', page=state['page'])
                except PermissionError:
                    logout()
                    return
                state['page'] = listing['page']
                count_label.set_text(f'共 {listing["total"]} 个用户')
                rows_holder.clear()
                with rows_holder:
                    if not listing['users']:
                        label('没有匹配的用户。', 'soft text-sm py-5')
                    for item in listing['users']:
                        with ui.row().classes('w-full items-center gap-3 border border-slate-200 rounded-lg p-3'):
                            ui.icon('account_circle').classes('text-2xl text-blue-600')
                            with ui.column().classes('flex-1 min-w-0 gap-0'):
                                label(item['username'], 'font-semibold text-sm')
                                label(f'ID {item["id"]} · 创建于 {item["created_at"]} · '
                                      f'数据集 {item["dataset_count"]} 个 · '
                                      f'授权根路径 {item["root_count"]} 个', 'tiny soft')
                            with ui.column().classes('gap-0 items-end'):
                                label('密码已设置' if item['password_set'] else '密码未设置',
                                      'tiny text-emerald-700' if item['password_set'] else 'tiny text-amber-700')
                                label(f'更新于 {item["password_updated_at"] or item["created_at"]}',
                                      'tiny soft')
                            ui.button('根路径', icon='folder_shared',
                                      on_click=lambda entry=item: edit_roots(entry)).props(
                                'outline dense no-caps')
                            ui.button('编辑账号', icon='edit', on_click=lambda entry=item: edit(entry)).props(
                                'outline dense no-caps')
                footer.clear()
                with footer:
                    label(f'第 {listing["page"]} / {listing["pages"]} 页', 'tiny soft')
                    previous = ui.button(icon='chevron_left', on_click=lambda: change_page(-1)).props(
                        'flat round dense')
                    next_button = ui.button(icon='chevron_right', on_click=lambda: change_page(1)).props(
                        'flat round dense')
                    if listing['page'] <= 1:
                        previous.disable()
                    if listing['page'] >= listing['pages']:
                        next_button.disable()

            render()
