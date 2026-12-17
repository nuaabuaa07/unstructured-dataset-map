"""ECharts options for dataset tag coverage on the dashboard."""

from __future__ import annotations


PALETTE = ('#2563eb', '#14b8a6', '#f59e0b', '#8b5cf6', '#ef6b6b',
           '#06b6d4', '#84cc16', '#ec4899')

CHART_TYPES = {
    'modality': 'donut', 'language': 'pie', 'training_stage': 'donut',
    'task_type': 'bar', 'source_organization': 'bar', 'dataset_series': 'bar',
    'file_format': 'donut', 'genre': 'pie', 'discipline': 'bar',
    'domain': 'donut', 'topic': 'bar',
}


def dashboard_chart_options(dimension: str, values: list[dict], mode: str) -> dict:
    """Chart weighted tag allocations with percentages on data labels."""
    if len(values) > 8:
        remainder = values[7:]
        visible = [*values[:7], {
            'name': '其余标签',
            'count': sum(item['count'] for item in remainder),
            'size': sum(item['size'] for item in remainder),
            'count_share': sum(item['count_share'] for item in remainder),
            'size_share': sum(item['size_share'] for item in remainder),
        }]
    else:
        visible = values
    share_key = 'count_share' if mode == 'count' else 'size_share'
    metric = 'count' if mode == 'count' else 'size'
    base = {
        'animationDuration': 450,
        'color': list(PALETTE),
        'tooltip': {'trigger': 'item'},
    }
    kind = CHART_TYPES.get(dimension, 'bar')
    if kind in {'pie', 'donut'}:
        data = [
            {'name': f"{item[share_key]:.1%}  {item['name']}", 'value': round(item[metric], 3)}
            for item in visible
        ]
        return {
            **base,
            'tooltip': {'trigger': 'item', 'formatter': '{b}<br/>统计值：{c}'},
            'series': [{
                'type': 'pie',
                'radius': ['31%', '53%'] if kind == 'donut' else '53%',
                'center': ['50%', '50%'],
                'minAngle': 3,
                'avoidLabelOverlap': True,
                'label': {'show': True, 'position': 'outside', 'formatter': '{b}',
                          'fontSize': 11, 'width': 85, 'overflow': 'truncate'},
                'labelLine': {'show': True, 'length': 8, 'length2': 5},
                'labelLayout': {'hideOverlap': True, 'moveOverlap': 'shiftY'},
                'data': data,
            }],
        }

    unit = ''
    divisor = 1
    if mode == 'size':
        maximum = max((item['size'] for item in visible), default=0)
        for threshold, candidate in ((1024 ** 4, 'TiB'), (1024 ** 3, 'GiB'),
                                     (1024 ** 2, 'MiB'), (1024, 'KiB')):
            if maximum >= threshold:
                unit, divisor = candidate, threshold
                break
        if not unit:
            unit = 'B'
    data = [
        {'value': round(item[metric] / divisor, 3),
         'label': {'show': True, 'position': 'top', 'formatter': f"{item[share_key]:.1%}",
                   'fontSize': 11, 'color': '#1d4ed8'}}
        for item in visible
    ]
    return {
        **base,
        'grid': {'left': 55 if mode == 'size' else 42, 'right': 12, 'top': 33, 'bottom': 75},
        'xAxis': {'type': 'category', 'data': [item['name'] for item in visible],
                  'axisTick': {'alignWithLabel': True},
                  'axisLabel': {'rotate': 35, 'width': 75, 'overflow': 'truncate'}},
        'yAxis': {'type': 'value', 'min': 0, 'name': '加权个数' if mode == 'count' else f'大小 ({unit})'},
        'series': [{'type': 'bar', 'data': data, 'barMaxWidth': 34,
                    'itemStyle': {'borderRadius': [5, 5, 0, 0]}}],
    }
