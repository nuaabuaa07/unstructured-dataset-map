"""One-click leaf-dataset registration and recognition controls."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from nicegui import ui

from .registration_workflows import STAGES, control_workflow, submit_workflow, workflow_rows
from .manual_datasets import preview_leaf_dataset_level
from .ui_common import has_management_access, label


STAGE_LABELS = {'scan': '数据集扫描', 'metadata': '元数据生成',
                'content': '内容识别', 'quality': '质量识别'}
STATUS_LABELS = {'pending': '等待执行', 'running': '执行中', 'pausing': '正在暂停',
                 'paused': '已暂停', 'terminating': '正在终止', 'terminated': '已终止',
                 'done': '完成', 'partial': '部分失败', 'failed': '失败'}


def registration_workflow_section(service, user_id: int) -> None:
    groups = {item['id']: item['name'] for item in service.endpoint_groups(user_id)
              if item.get('endpoints')}
    settings = service.settings(user_id)
    client = ui.context.client
    label('一键注册识别数据集', 'text-xl font-semibold mt-9')
    label('仅接受没有子目录的叶子目录；按勾选顺序执行。节点失败或因重复任务跳过时，后续节点继续处理已注册数据集。',
          'tiny soft')
    with ui.column().classes('surface w-full p-5 mt-4 gap-3'):
        path = ui.input('叶子数据集目录（绝对路径）').props('outlined').classes('w-full mono')
        root_options = {item['path']: item['path'] for item in service.roots(user_id)
                        if item['enabled']}
        root_options['__parent__'] = '明确使用输入目录的直接父目录作为新数据根（L1）'
        root_choice = ui.select(root_options, label='数据根目录', value=None).props(
            'outlined dense clearable').classes('w-full')
        confirm_new_root = ui.checkbox('我确认使用直接父目录作为数据根；不会自动注册中间目录', value=False)
        label('若同时保留更上层的扫描根目录，后续全量扫描仍可能重新规划该路径的层级；'
              '推荐先在原根目录下注册必要的上游数据集。', 'tiny soft')
        level_preview = label('选择目录与数据根后，点击“预览层级”。', 'tiny soft')
        previewed = {'selection': None}

        def root_plan() -> tuple[str | None, bool]:
            if root_choice.value == '__parent__':
                return str(Path(path.value or '').expanduser().parent), bool(confirm_new_root.value)
            return root_choice.value, False

        async def preview():
            try:
                root_path, confirmed = root_plan()
                plan = await asyncio.to_thread(preview_leaf_dataset_level, service, user_id,
                    path.value or '', root_path, confirm_new_root=confirmed)
                if not client.is_deleted:
                    parent = (service.dataset(user_id, plan['parent_id'])['path']
                              if plan['parent_id'] else '无（L1）')
                    level_preview.text = (f"预计：L{plan['level']} · 父级：{parent} · "
                                          f"根目录：{plan['root_path']} · "
                                          f"{'沿用已有注册' if plan['existing'] else '新增注册'}")
                    previewed['selection'] = (path.value, root_choice.value, confirmed)
            except Exception as exc:
                if not client.is_deleted:
                    level_preview.text = f'无法确定层级：{exc}'
                    previewed['selection'] = None

        ui.button('预览层级', icon='account_tree', on_click=preview).props('outline dense no-caps')
        enabled = {}
        inputs = {}
        for stage in STAGES:
            with ui.expansion(STAGE_LABELS[stage], icon='tune').classes('w-full border rounded-lg'):
                enabled[stage] = ui.checkbox(f'执行{STAGE_LABELS[stage]}', value=True)
                if stage == 'scan':
                    label('只检查并注册当前叶子目录，统计文件元信息；不会递归扫描父目录或修改原文件。',
                          'tiny soft')
                    inputs[stage] = {'skip_existing': ui.checkbox('跳过已注册数据集的重新扫描', value=True)}
                else:
                    default_group = settings.get('metadata_llm_group_id') if stage == 'metadata' else next(iter(groups), None)
                    group = ui.select(groups, value=default_group if default_group in groups else next(iter(groups), None),
                                      label='Endpoint Group').props('outlined dense').classes('w-72')
                    concurrency = ui.number('并发数', value=1, min=1,
                                            max=service.config.max_llm_concurrency,
                                            precision=0).props('outlined dense').classes('w-36')
                    inputs[stage] = {'group': group, 'concurrency': concurrency}
                    if stage == 'metadata':
                        inputs[stage]['force'] = ui.checkbox('重新生成已有元数据', value=False)
                    else:
                        inputs[stage]['sample_limit'] = ui.number(
                            '每个数据集抽样条数', value=5000 if stage == 'content' else 100000,
                            min=1, precision=0).props('outlined dense').classes('w-48')
                        inputs[stage]['method'] = ui.select(
                            {'file_prefix': '文件前缀抽样', 'bottom_k': 'Bottom-K 抽样'},
                            value='file_prefix', label='抽样方式').props('outlined dense').classes('w-64')

        async def submit():
            stages = [stage for stage in STAGES if enabled[stage].value]
            options = {}
            root_path, confirmed = root_plan()
            if 'scan' in stages and not root_choice.value:
                ui.notify('请先选择数据根目录并预览层级', type='warning')
                return
            if 'scan' in stages and previewed['selection'] != (
                    path.value, root_choice.value, confirmed):
                ui.notify('请先预览当前目录的父级与 L 等级', type='warning')
                return
            options['catalog'] = {'root_path': root_path,
                                  'confirm_new_root': confirmed}
            for stage in stages:
                if stage == 'scan':
                    options[stage] = {'skip_existing': bool(inputs[stage]['skip_existing'].value)}
                    continue
                controls = inputs[stage]
                if not controls['group'].value:
                    ui.notify(f'请为{STAGE_LABELS[stage]}选择 Endpoint Group', type='warning')
                    return
                options[stage] = {'group_id': int(controls['group'].value),
                                  'concurrency': int(controls['concurrency'].value or 1)}
                if stage == 'metadata':
                    options[stage]['force'] = bool(controls['force'].value)
                else:
                    options[stage].update(sample_limit=int(controls['sample_limit'].value or 1),
                                          sampling_method=controls['method'].value)
            try:
                workflow_id = await asyncio.to_thread(submit_workflow, service, user_id,
                    path.value or '', stages, options,
                    management_access=has_management_access())
                if not client.is_deleted:
                    ui.notify(f'任务 #{workflow_id} 已提交', type='positive')
                    await refresh()
            except Exception as exc:
                if not client.is_deleted:
                    ui.notify(str(exc), type='negative', timeout=7000)

        ui.button('开始注册识别', icon='play_arrow', on_click=submit).props('color=primary no-caps')
        label('任务进度', 'section-title mt-4')
        holder = ui.column().classes('w-full gap-2')

        async def action(workflow_id: int, operation: str):
            try:
                changed = await asyncio.to_thread(control_workflow, service, user_id,
                                                  workflow_id, operation)
                if not client.is_deleted:
                    ui.notify('操作已提交' if changed else '当前状态不支持此操作')
                    await refresh()
            except Exception as exc:
                if not client.is_deleted:
                    ui.notify(str(exc), type='negative')

        async def refresh():
            rows = await asyncio.to_thread(workflow_rows, service, user_id)
            if client.is_deleted or not client.has_socket_connection:
                return
            holder.clear()
            with holder:
                if not rows:
                    label('暂无一键注册识别任务', 'tiny soft')
                for item in rows:
                    stages = json.loads(item['stages_json'])
                    current = stages[item['stage_index']] if item['stage_index'] < len(stages) else None
                    summaries = json.loads(item['stage_summary_json'])
                    with ui.column().classes('w-full border rounded-lg p-3 gap-1'):
                        label(f"任务 #{item['id']} · {STATUS_LABELS.get(item['status'], item['status'])} · "
                              f"{STAGE_LABELS.get(current, '全部节点结束')}", 'text-sm font-medium')
                        label(item['path'], 'tiny mono break-all')
                        label(f"提交：{item['created_at']} · 开始：{item['started_at'] or '-'} · "
                              f"结束：{item['finished_at'] or '-'}", 'tiny soft')
                        if item['error']:
                            label(item['error'], 'tiny text-red-700')
                        for stage in stages:
                            summary = summaries.get(stage)
                            if summary:
                                label(f"{STAGE_LABELS[stage]}：{json.dumps(summary, ensure_ascii=False)}", 'tiny soft')
                        with ui.row().classes('items-center gap-2'):
                            ui.button('暂停', icon='pause', on_click=lambda wid=item['id']: action(wid, 'pause')).props(
                                'flat dense no-caps').set_visibility(item['status'] in {'pending', 'running'})
                            ui.button('继续', icon='play_arrow', on_click=lambda wid=item['id']: action(wid, 'resume')).props(
                                'flat dense no-caps').set_visibility(item['status'] == 'paused')
                            ui.button('终止', icon='stop', on_click=lambda wid=item['id']: action(wid, 'terminate')).props(
                                'flat dense no-caps color=negative').set_visibility(
                                    item['status'] in {'pending', 'running', 'pausing', 'paused'})

        ui.timer(5, refresh)
        ui.timer(0.05, refresh, once=True)
