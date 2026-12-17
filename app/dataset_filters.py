"""SQLite-backed dataset facet counts and tree match predicates."""

from __future__ import annotations

import json
import time
from collections import Counter
from collections.abc import Callable
from urllib.parse import urlencode


def facet_explorer_url(dimension: str, value: str) -> str:
    """Link a dashboard tag to the dataset-level explorer view."""
    return '/directory?' + urlencode({'view': 'dataset', 'dimension': dimension, 'tag': value})


def search_hit(item: dict, query: str) -> bool:
    needle = query.strip().lower()
    if not needle:
        return True
    searchable = item.get('_search_text')
    if searchable is None:
        searchable = ' '.join((item.get('name') or '', item.get('name_zh') or '',
                               item.get('path') or '', item.get('tags_json') or '')).lower()
    return needle in searchable


def tag_sets(item: dict) -> dict[str, set[str]]:
    """Parse tags once per loaded dataset, including malformed/empty values."""
    if '_tag_sets' not in item:
        try:
            tags = json.loads(item.get('tags_json') or '{}')
        except (TypeError, ValueError):
            tags = {}
        item['_tag_sets'] = {
            dimension: set(str(value) for value in values)
            for dimension, values in tags.items() if isinstance(values, list)
        } if isinstance(tags, dict) else {}
    return item['_tag_sets']


def prepare_dataset_filters(items: list[dict]) -> None:
    """Warm reusable search and tag data before rendering the explorer."""
    for item in items:
        item['_search_text'] = ' '.join((item.get('name') or '', item.get('name_zh') or '',
                                       item.get('path') or '', item.get('tags_json') or '')).lower()
        tag_sets(item)


def level_hit(item: dict, level: int | str) -> bool:
    return level == 'all' or int(item['level']) <= int(level)


CREATION_PERIOD_DAYS = {'week': 7, 'month': 30, 'year': 365}


def creation_time_hit(item: dict, period: str, now: float | None = None) -> bool:
    """Unknown directory birth times are excluded from recent periods."""
    if period == 'all':
        return True
    days = CREATION_PERIOD_DAYS[period]
    created = item.get('_directory_created_at')
    if created is None:
        return False
    current = time.time() if now is None else now
    return current - days * 86400 <= float(created) <= current


def tree_children(by_parent: dict[int | None, list[dict]], parent_id: int | None,
                  root_id: int, matches: Callable[[dict], bool],
                  *, unrestricted: bool = False) -> list[dict]:
    """Manual expansion browses every direct child; initial tree keeps matches."""
    return [item for item in by_parent.get(parent_id, [])
            if item['root_id'] == root_id and (unrestricted or matches(item))]


def dataset_hit(item: dict, query: str, level: int | str,
                filters: dict[str, set[str]], exclusions: dict[str, set[str]] | None = None) -> bool:
    if not search_hit(item, query) or not level_hit(item, level):
        return False
    if not filters and not exclusions:
        return True
    tags = tag_sets(item)
    return (all(bool(tags.get(dimension, set()) & values)
                for dimension, values in filters.items() if values)
            and not any(tags.get(dimension, set()) & values
                        for dimension, values in (exclusions or {}).items() if values))


def auto_expansion_paths(items: list[dict], level: int,
                         matches: Callable[[dict], bool], limit: int = 800
                         ) -> tuple[int, set[int], set[int], set[int]]:
    """Expand target-level hits, then use spare capacity for shallower matches."""
    by_id = {item['id']: item for item in items}
    target_hits = []
    shallower_hits = []
    root_ids = set()
    for item in items:
        if not matches(item):
            continue
        root_ids.add(item['root_id'])
        if item['level'] == level:
            target_hits.append(item)
        elif item['level'] < level:
            shallower_hits.append(item)

    visible_ids = set()
    open_ids = set()
    selected_hits = target_hits[:limit]
    for hit in selected_hits:
        visible_ids.add(hit['id'])
        parent_id = hit['parent_id']
        while parent_id is not None:
            parent = by_id.get(parent_id)
            if parent is None:
                break
            visible_ids.add(parent['id'])
            open_ids.add(parent['id'])
            parent_id = parent['parent_id']

    for hit in sorted(shallower_hits, key=lambda item: (-item['level'], item['path'])):
        if len(selected_hits) >= limit:
            break
        if hit['id'] in visible_ids:
            continue
        selected_hits.append(hit)
        visible_ids.add(hit['id'])
        parent_id = hit['parent_id']
        while parent_id is not None:
            parent = by_id.get(parent_id)
            if parent is None:
                break
            visible_ids.add(parent['id'])
            open_ids.add(parent['id'])
            parent_id = parent['parent_id']
    return len(target_hits), visible_ids, open_ids, root_ids


def facet_counts(items: list[dict], query: str, level: int | str) -> tuple[int, dict[str, Counter]]:
    candidates = [item for item in items if search_hit(item, query) and level_hit(item, level)]
    counters: dict[str, Counter] = {}
    for item in candidates:
        for dimension, values in tag_sets(item).items():
            counters.setdefault(dimension, Counter()).update(values)
    return len(candidates), counters


def facet_dimension_counts(items: list[dict], query: str, level: int | str) -> dict[str, int]:
    """Count distinct matching datasets with at least one tag per dimension."""
    counts: Counter = Counter()
    for item in items:
        if not search_hit(item, query) or not level_hit(item, level):
            continue
        counts.update(dimension for dimension, values in tag_sets(item).items() if values)
    return dict(counts)
