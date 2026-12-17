"""Separate, opt-in automation configuration; manual settings are never scheduler inputs."""

from __future__ import annotations

import asyncio

from nicegui import ui

from .services import PlatformService
from .ui_concurrency import concurrency_control
from .ui_common import label, shell


def automation_page(service: PlatformService):
    user, main = shell(service, '/automation', '自动化扫描与元数据生成',
                       '独立配置自动任务；默认关闭，不影响手动扫描和手动生成。')
    if not user:
        return
    uid = user['id']
    config = service.automation(uid)
    groups = {item['id']: item['name'] for item in service.endpoint_groups(uid)}
    active_roots = [item for item in service.roots(uid) if item['enabled']]
    rules = service.rules(uid)

    with main:
        with ui.row().classes('w-full justify-between mt-6'):
            label('自动化配置', 'section-title')
            ui.button('返回数据集识别', icon='arrow_back', on_click=lambda: ui.navigate.to('/registry', new_tab=True)).props('flat no-caps')
        with ui.column().classes('surface w-full p-5 mt-3 gap-4'):
            label(f"沿用当前账号已启用的 {len(active_roots)} 个数据根目录、"
                  f"{sum(item['kind'] == 'allow' for item in rules)} 条白名单、"
                  f"{sum(item['kind'] == 'deny' for item in rules)} 条黑名单。",
                  'text-xs soft')
            with ui.row().classes('items-center gap-5 flex-wrap'):
                enabled = ui.switch('启动自动化', value=bool(config['enabled']))
                interval = ui.number('间隔时间（秒）', value=config['interval_seconds'],
                                     min=60, step=60).props('outlined dense').classes('w-48')
            label('自动路径扫描', 'section-title mt-2')
            with ui.row().classes('items-center gap-5 flex-wrap'):
                skip_existing = ui.checkbox('跳过已有数据集', value=bool(config['scan_skip_existing']))
                use_llm = ui.checkbox('LLM 优化名称', value=bool(config['scan_use_llm']))
                detect_llm = ui.checkbox('LLM 辅助检测', value=bool(config['scan_llm_detect']))
                scan_group = ui.select(groups, value=config['scan_llm_group_id'],
                                       label='扫描 Endpoint Group').props('outlined dense clearable').classes('w-72')
                scan_concurrency = concurrency_control(
                    service, uid, scan_group, config['scan_llm_concurrency'])
            label('扫描后元数据生成', 'section-title mt-2')
            with ui.row().classes('items-center gap-5 flex-wrap'):
                after_scan = ui.switch('自动扫描后自动构建元数据', value=bool(config['metadata_after_scan']))
                meta_group = ui.select(groups, value=config['metadata_llm_group_id'],
                                       label='元数据 Endpoint Group').props('outlined dense clearable').classes('w-72')
                meta_concurrency = concurrency_control(
                    service, uid, meta_group, config['metadata_llm_concurrency'])
            meta_mode = ui.radio({'missing': '跳过已构建元信息的数据集', 'full': '全量数据集更新'},
                                 value=config['metadata_mode']).props('inline')
            label('全量更新会保留旧元信息快照；请评估模型调用量后再启用。', 'tiny soft')

            def save():
                try:
                    if scan_concurrency.value is None or meta_concurrency.value is None:
                        raise ValueError('请填写自动化任务的最大并发数')
                    service.save_automation(uid, enabled=bool(enabled.value),
                                            interval_seconds=int(interval.value or 300),
                                            scan_use_llm=bool(use_llm.value),
                                            scan_llm_detect=bool(detect_llm.value),
                                            scan_llm_group_id=scan_group.value,
                                            scan_skip_existing=bool(skip_existing.value),
                                            metadata_after_scan=bool(after_scan.value),
                                            metadata_mode=meta_mode.value,
                                            metadata_llm_group_id=meta_group.value,
                                            scan_llm_concurrency=scan_concurrency.value,
                                            metadata_llm_concurrency=meta_concurrency.value)
                    ui.notify('自动化配置已保存')
                except Exception as exc:
                    ui.notify(str(exc), type='negative')

            async def import_file(event):
                try:
                    await asyncio.to_thread(service.import_automation, uid, await event.file.read())
                    ui.notify('自动化配置已导入，请刷新页面核对')
                except Exception as exc:
                    ui.notify(str(exc), type='negative')

            with ui.row().classes('gap-2 flex-wrap'):
                ui.button('保存配置', icon='save', on_click=save).props('color=primary no-caps')
                ui.button('导出自动化配置', icon='download', on_click=lambda: ui.download.content(
                    service.export_automation(uid), 'automation-config.json', 'application/json')).props('outline no-caps')
                ui.button('导入自动化配置', icon='upload_file',
                          on_click=lambda: uploader.run_method('pickFiles')).props('outline no-caps')
                with ui.element('div').classes('hidden'):
                    uploader = ui.upload(on_upload=import_file, auto_upload=True,
                                         max_file_size=100_000).props('accept=.json')
            label(f"上次执行：{config['last_run_at'] or '尚未执行'}" +
                  (f" · 错误：{config['last_error']}" if config['last_error'] else ''), 'tiny soft')
