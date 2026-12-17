"""Shared presentation for dataset content profiles."""

from __future__ import annotations

import re

from nicegui import ui

from .ui_common import label


def content_chart_options(dimension: dict) -> dict:
    values = dimension['stats'].get('values') or []
    kind = dimension['chart_type']
    sample_size = dimension['stats'].get('sample_size') or sum(item['count'] for item in values)

    def percentage(count: int) -> str:
        if not sample_size:
            return '0%'
        share = count / sample_size
        return '<0.1%' if 0 < share < 0.001 else f'{share:.1%}'

    if kind == 'line':
        values = sorted(values, key=lambda item: item['name'])
    elif kind == 'histogram':
        def numeric_sort(item):
            try:
                match = re.match(r'^\s*[-+]?(?:\d+(?:\.\d*)?|\.\d+)', item['name'])
                return float(match.group()) if match else float('inf')
            except (TypeError, ValueError):
                return float('inf')
        values = sorted(values, key=numeric_sort)
    base = {'tooltip': {'trigger': 'axis' if kind != 'donut' else 'item'},
            'animationDuration': 250}
    if kind == 'donut':
        return {**base, 'series': [{'type': 'pie', 'radius': ['38%', '68%'],
                'data': [{'name': item['name'], 'value': item['count'],
                          'label': {'formatter': f"{item['name']}: {percentage(item['count'])}"}}
                         for item in values],
                'label': {'show': True, 'overflow': 'truncate', 'width': 115}}]}
    if kind == 'line':
        return {**base, 'grid': {'left': 48, 'right': 24, 'top': 20, 'bottom': 60},
                'xAxis': {'type': 'category', 'data': [item['name'] for item in values],
                          'axisLabel': {'rotate': 35}}, 'yAxis': {'type': 'value'},
                'series': [{'type': 'line', 'smooth': False,
                            'data': [item['count'] for item in values]}]}
    return {**base, 'grid': {'left': 112, 'right': 62, 'top': 15, 'bottom': 28},
            'xAxis': {'type': 'value', 'splitNumber': 2, 'minInterval': 1,
                      'axisLabel': {'hideOverlap': True,
                                    ':formatter': "(value) => value >= 1000 ? `${+(value / 1000).toFixed(1)}K` : value"}},
            'yAxis': {'type': 'category', 'data': [item['name'] for item in reversed(values)],
                      'axisLabel': {'width': 102, 'overflow': 'truncate'}},
            'series': [{'type': 'bar', 'barMaxWidth': 25,
                        'label': {'show': True, 'position': 'right', 'distance': 4,
                                  'color': '#334155', 'fontSize': 10, 'fontWeight': 600},
                        'data': [{'value': item['count'],
                                  'label': {'formatter': percentage(item['count'])}}
                                 for item in reversed(values)]}]}


def render_field_profile(fields: list[dict]) -> None:
    categories = [('dimension', '维度字段'), ('content', '内容字段'),
                  ('identifier', '标识字段'), ('metadata', '元数据字段'),
                  ('other', '其他字段')]
    columns = [
        {'name': 'field_path', 'label': '字段名', 'field': 'field_path', 'align': 'left'},
        {'name': 'value_type', 'label': '类型', 'field': 'value_type', 'align': 'left'},
        {'name': 'enum_count', 'label': '字段枚举个数', 'field': 'enum_count', 'align': 'right'},
        {'name': 'null_rate', 'label': '字段空值率', 'field': 'null_rate', 'align': 'right'},
        {'name': 'distinct_count', 'label': '不同值个数', 'field': 'distinct_count', 'align': 'right'},
        {'name': 'semantic_type', 'label': '字段类型', 'field': 'semantic_type', 'align': 'left'},
    ]
    for key, title in categories:
        members = [field for field in fields if field.get('semantic_type') == key]
        if not members:
            continue
        label(f'{title} · {len(members)} 个', 'text-sm font-semibold mt-3')
        table_rows = [{
            'field_path': field['field_path'],
            'value_type': field['value_type'],
            'enum_count': field.get('enum_count', 0) if key == 'dimension' else '—',
            'null_rate': f"{field.get('null_rate', 1 - field['coverage']):.1%}",
            'distinct_count': field['distinct_count'],
            'semantic_type': title,
        } for field in members]
        ui.table(columns=columns, rows=table_rows, row_key='field_path',
                 pagination=10).classes('w-full')
