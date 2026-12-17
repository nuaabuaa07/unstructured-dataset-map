"""Shared, group-aware concurrency control for manual and automated tasks."""

from __future__ import annotations

import json

from nicegui import ui

from .services import PlatformService
from .ui_common import label


def concurrency_control(service: PlatformService, user_id: int, group_select,
                        saved_value: int, title: str = '最大并发数'):
    def limit_hint(group_id: int | None, available: int) -> str:
        row = service.db.one('SELECT endpoints_json FROM endpoint_groups WHERE id=? AND user_id=?',
                             (group_id, user_id)) if group_id else None
        endpoints = len(json.loads(row['endpoints_json'])) if row else 0
        return (f'可用上限 {available} = 组内 {endpoints} 个地址与服务器上限 '
                f'{service.config.max_llm_concurrency} 的较小值；服务器上限由 config.yaml 的 '
                'vllm.max_concurrency 配置')

    maximum = service.available_llm_concurrency(user_id, group_select.value)
    control = ui.number(title, value=min(saved_value or maximum, maximum), min=1, max=maximum,
                        step=1, precision=0).props('outlined dense').classes('w-36')
    hint = label(limit_hint(group_select.value, maximum), 'tiny soft')

    def update_limit(_=None):
        previous = control.max
        available = service.available_llm_concurrency(user_id, group_select.value)
        control.max = available
        if control.value is None or control.value == previous or control.value > available:
            control.value = available
        hint.text = limit_hint(group_select.value, available)

    group_select.on_value_change(update_limit)
    return control
