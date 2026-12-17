"""Small, evidence-based helpers for the training dataset explorer."""

from __future__ import annotations

import json
from pathlib import Path


INTENT_DIMENSIONS = ('training_stage', 'task_type', 'domain', 'language', 'data_structure')


def dataset_tags(item: dict) -> dict[str, list[str]]:
    source = item.get('tags_json') or '{}'
    cached = item.get('_parsed_tags_cache')
    if cached and cached[0] == source:
        return cached[1]
    try:
        raw = json.loads(source)
    except (TypeError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    result = {key: [str(value) for value in values] for key, values in raw.items()
              if isinstance(values, list)}
    item['_parsed_tags_cache'] = (source, result)
    return result


def infer_intent(text: str, dimensions: dict) -> dict[str, set[str]]:
    """Extract only explicit catalog values; never invent an AI classification."""
    found: dict[str, set[str]] = {}
    lowered = text.lower()
    for key in INTENT_DIMENSIONS:
        values = dimensions.get(key, {}).get('values') or []
        matches = {str(value) for value in values if str(value).lower() in lowered}
        if matches:
            found[key] = matches
    aliases = {
        'sft': ('training_stage', '监督微调'),
        'dpo': ('training_stage', '偏好训练'),
        'rlhf': ('training_stage', '强化学习'),
        'cpt': ('training_stage', '持续预训练'),
        '预训练': ('training_stage', '预训练'),
        '评测集': ('training_stage', '评测'),
        '测试集': ('training_stage', '评测'),
    }
    for token, (key, value) in aliases.items():
        if token in lowered:
            found.setdefault(key, set()).add(value)
    # Specific stage wins over a generic substring such as “预训练” in “持续预训练”.
    if '持续预训练' in found.get('training_stage', set()):
        found['training_stage'].discard('预训练')
    return {key: values for key, values in found.items() if values}


def matches_filters(item: dict, filters: dict[str, set[str]], query: str = '') -> bool:
    tags = dataset_tags(item)
    tag_hit = any(set(tags.get(key, [])) & values for key, values in filters.items() if values)
    words = query.strip().lower().split()
    if not any(filters.values()) and not words:
        return True
    if not words:
        return tag_hit
    haystack = ' '.join((item.get('name') or '', item.get('name_zh') or '', item.get('path') or '',
                         item.get('description') or '', item.get('tags_json') or '')).lower()
    return tag_hit or all(word in haystack for word in words)


def keyword_match_rank(item: dict, query: str) -> int:
    """Prefer path matches, then names, then descriptions and tags."""
    words = query.strip().lower().split()
    if not words:
        return 0
    path = (item.get('path') or '').lower()
    name = (item.get('name') or '').lower()
    name_zh = (item.get('name_zh') or '').lower()
    if all(word in path for word in words):
        return 4 if any(word in path.rsplit('/', 1)[-1] for word in words) else 3
    if all(word in name or word in name_zh for word in words):
        return 2
    haystack = ' '.join((name, name_zh, path, item.get('description') or '',
                         item.get('tags_json') or '')).lower()
    return 1 if all(word in haystack for word in words) else 0


def matched_dimension_count(item: dict, filters: dict[str, set[str]]) -> int:
    tags = dataset_tags(item)
    return sum(bool(set(tags.get(key, [])) & values) for key, values in filters.items() if values)


def unmet_conditions(item: dict, filters: dict[str, set[str]]) -> list[str]:
    tags = dataset_tags(item)
    titles = {'training_stage': '训练阶段', 'task_type': '任务类型', 'domain': '领域',
              'language': '语言', 'data_structure': '数据结构', 'license': '许可证'}
    gaps = []
    for key, values in filters.items():
        if not values or set(tags.get(key, [])) & values:
            continue
        known = tags.get(key, [])
        title = titles.get(key, key)
        gaps.append(f'{title}未标注' if not known else f'{title}不匹配（当前：{"、".join(known[:2])}）')
    return gaps


def candidate_assessment(item: dict, filters: dict[str, set[str]]) -> tuple[list[str], list[str]]:
    tags = dataset_tags(item)
    reasons = []
    for key, title in (('training_stage', '训练阶段'), ('task_type', '任务类型'),
                       ('domain', '领域'), ('language', '语言'), ('data_structure', '数据结构')):
        matched = set(tags.get(key, [])) & filters.get(key, set())
        if matched:
            reasons.append(f'{title}匹配：{"、".join(sorted(matched))}')
    if not reasons:
        reasons.append('符合当前搜索与筛选条件' if filters else '可查看标签与样本进一步判断用途')
    risks = []
    if not tags.get('license'):
        risks.append('许可证待确认')
    if not item.get('readme_path'):
        risks.append('缺少 README')
    if not item.get('sample_paths') or item.get('sample_paths') == '[]':
        risks.append('暂无可用样本路径')
    if not item.get('metadata_updated_at'):
        risks.append('元信息未生成')
    return reasons, risks


def distinct_selected_bytes(items: list[dict]) -> tuple[int, bool]:
    """Avoid counting both a registered parent dataset and its child twice."""
    paths = sorted(((Path(item['path']), int(item.get('total_bytes') or 0)) for item in items),
                   key=lambda pair: len(pair[0].parts))
    kept: list[Path] = []
    total = 0
    nested = False
    for path, size in paths:
        if any(parent == path or parent in path.parents for parent in kept):
            nested = True
            continue
        kept.append(path)
        total += size
    return total, nested
