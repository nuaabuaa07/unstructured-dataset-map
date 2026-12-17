"""Dataset overview metrics with an explicit JSONL-equivalent size estimate."""

from __future__ import annotations

import json
from collections import Counter
from decimal import Decimal, InvalidOperation


OTHER_LABEL = '其他'
TAG_CONFIDENCE_THRESHOLD = Decimal('0.50')


JSONL_EQUIVALENT_FACTORS = {
    'json': 1.0,
    'jsonl': 1.0,
    'ndjson': 1.0,
    'txt': 1.1,
    'parquet': 4.0,
    'json.zst': 3.5,
    'json.zsd': 3.5,
    'jsonl.zst': 3.5,
    'jsonl.zsd': 3.5,
    'ndjson.zst': 3.5,
    'ndjson.zsd': 3.5,
    'txt.zst': 3.85,
    'txt.zsd': 3.85,
    'json.gz': 3.0,
    'jsonl.gz': 3.0,
    'ndjson.gz': 3.0,
    'txt.gz': 3.3,
}


def _mapping(raw: str | dict | None) -> dict[str, int]:
    try:
        value = json.loads(raw or '{}') if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return {}
    if not isinstance(value, dict):
        return {}
    result = {}
    for key, size in value.items():
        try:
            result[str(key)] = max(0, int(size))
        except (TypeError, ValueError):
            continue
    return result


def jsonl_equivalent_format_bytes(dataset: dict) -> dict[str, int]:
    """Estimate JSONL bytes for each scanned format of a dataset."""
    sizes = _mapping(dataset.get('format_bytes_json'))
    if sizes:
        return {file_format: round(size * JSONL_EQUIVALENT_FACTORS.get(file_format, 1.0))
                for file_format, size in sizes.items()}
    # Registrations created before per-format accounting retain a usable, clearly
    # approximate fallback until their next scan backfills format_bytes_json.
    try:
        raw_formats = dataset.get('formats') or '[]'
        formats = json.loads(raw_formats) if isinstance(raw_formats, str) else raw_formats
    except (TypeError, ValueError):
        formats = []
    formats = list(dict.fromkeys(str(file_format) for file_format in formats
                                 if isinstance(file_format, str))) if isinstance(formats, list) else []
    total = max(0, int(dataset.get('total_bytes') or 0))
    if not formats:
        return {'unknown': total}
    return {file_format: round(total / len(formats) *
                               JSONL_EQUIVALENT_FACTORS.get(file_format, 1.0))
            for file_format in formats}


def jsonl_equivalent_bytes(dataset: dict) -> int:
    """Estimate uncompressed JSONL bytes from per-format scan byte totals."""
    return sum(jsonl_equivalent_format_bytes(dataset).values())


def _shares(weights: dict[str, Decimal], total: Decimal) -> dict[str, float]:
    """Round to tenths of a percent while keeping displayed shares at 100%."""
    if not total:
        return {name: 0.0 for name in weights}
    units = {name: int(weight * 1000 // total) for name, weight in weights.items()}
    remaining = 1000 - sum(units.values())
    order = sorted(weights, key=lambda name: (-(weights[name] * 1000 % total), name))
    for name in order[:remaining]:
        units[name] += 1
    return {name: units[name] / 1000 for name in weights}


def _json_dict(raw: str | dict | None) -> dict:
    try:
        value = json.loads(raw or '{}') if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _qualified_labels(dataset: dict, dimension: str) -> dict[str, Decimal]:
    tags = _json_dict(dataset.get('tags_json'))
    if dimension == 'file_format':
        try:
            raw_formats = dataset.get('formats') or '[]'
            formats = json.loads(raw_formats) if isinstance(raw_formats, str) else raw_formats
        except (TypeError, ValueError):
            formats = []
        if not isinstance(formats, list) or not formats:
            formats = [name for name in jsonl_equivalent_format_bytes(dataset) if name != 'unknown']
        return {str(value).strip(): Decimal(1) for value in formats
                if value is not None and str(value).strip()}

    labels = tags.get(dimension)
    if not isinstance(labels, list):
        return {}
    allowed = {str(value).strip() for value in labels if value is not None and str(value).strip()}
    details = _json_dict(dataset.get('metadata_details_json')).get('tag_details')
    entries = details.get(dimension) if isinstance(details, dict) else None
    if not isinstance(entries, list):
        return {}
    qualified: dict[str, Decimal] = {}
    for item in entries:
        if not isinstance(item, dict):
            continue
        name = str(item.get('value') or '').strip()
        if name not in allowed:
            continue
        try:
            confidence = Decimal(str(item.get('confidence')))
        except (InvalidOperation, TypeError, ValueError):
            continue
        if not confidence.is_finite() or not TAG_CONFIDENCE_THRESHOLD <= confidence <= 1:
            continue
        qualified[name] = max(qualified.get(name, Decimal(0)), confidence)
    return qualified


def tag_distribution(datasets: list[dict], dimension: str) -> list[dict]:
    """Partition count and JSONL-equivalent size over qualified tag confidences."""
    counts: Counter = Counter()
    sizes: Counter = Counter()
    total_size = Decimal(sum(dataset['_jsonl_equivalent_bytes'] if '_jsonl_equivalent_bytes' in dataset
                             else jsonl_equivalent_bytes(dataset) for dataset in datasets))
    for dataset in datasets:
        qualified = _qualified_labels(dataset, dimension)
        if not qualified:
            qualified = {OTHER_LABEL: Decimal(1)}
        confidence_total = sum(qualified.values())
        estimated_size = Decimal(dataset['_jsonl_equivalent_bytes'] if '_jsonl_equivalent_bytes' in dataset
                                 else jsonl_equivalent_bytes(dataset))
        for name, confidence in qualified.items():
            fraction = confidence / confidence_total
            counts[name] += fraction
            sizes[name] += estimated_size * fraction
    total_count = Decimal(len(datasets))
    count_shares = _shares(counts, total_count)
    size_shares = _shares(sizes if total_size else counts, total_size if total_size else total_count)
    return [{
        'name': name,
        'count': float(counts[name]),
        'count_share': count_shares[name],
        'size': float(sizes[name]),
        'size_share': size_shares[name],
    } for name in sorted(counts, key=lambda value: (-counts[value], value))]
