"""Versioned, YAML-backed label vocabulary and prompt templates."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml

from .config import Config, PROJECT_DIR


def _path(config: Config, name: str) -> Path:
    local = config.project_dir / 'config' / name
    return local if local.is_file() else PROJECT_DIR / 'config' / name


def load_metadata_spec(config: Config) -> tuple[dict[str, Any], dict[str, Any]]:
    schema = yaml.safe_load(_path(config, 'metadata_schema.yaml').read_text(encoding='utf-8'))
    prompts = yaml.safe_load(_path(config, 'prompts.yaml').read_text(encoding='utf-8'))
    if not isinstance(schema, dict) or not isinstance(schema.get('dimensions'), dict):
        raise ValueError('metadata_schema.yaml 缺少 dimensions')
    if not isinstance(prompts, dict) or not isinstance(prompts.get('metadata_identification'), dict):
        raise ValueError('prompts.yaml 缺少 metadata_identification')
    for key, spec in schema['dimensions'].items():
        if not isinstance(spec, dict) or spec.get('type') not in {'enum', 'open', 'deterministic'}:
            raise ValueError(f'标签维度 {key} 配置无效')
        if spec['type'] == 'enum' and not isinstance(spec.get('values'), list):
            raise ValueError(f'枚举维度 {key} 缺少 values')
    return schema, prompts


def public_dimensions(schema: dict) -> dict:
    return {key: {part: value for part, value in spec.items() if part in {'label', 'type', 'values', 'max_values'}}
            for key, spec in schema['dimensions'].items()}


def normalize_value(schema: dict, dimension: str, value: object) -> str | None:
    spec = schema['dimensions'].get(dimension)
    if not spec or spec['type'] == 'deterministic' or not isinstance(value, (str, int, float)):
        return None
    text = str(value).strip()[:80]
    if not text:
        return None
    aliases = schema.get('aliases', {}).get(dimension, {})
    alias_map = {str(alias).casefold(): str(canonical) for alias, canonical in aliases.items()}
    text = alias_map.get(text.casefold(), text)
    if spec['type'] == 'enum':
        allowed = {str(item).casefold(): str(item) for item in spec['values']}
        return allowed.get(text.casefold())
    return text


def normalize_tags(schema: dict, raw: object, deterministic_formats: list[str]) -> dict[str, list[str]]:
    source = raw if isinstance(raw, dict) else {}
    result: dict[str, list[str]] = {}
    for dimension, spec in schema['dimensions'].items():
        if spec['type'] == 'deterministic':
            result[dimension] = list(dict.fromkeys(deterministic_formats)) if dimension == 'file_format' else []
            continue
        values = source.get(dimension) or []
        if isinstance(values, str):
            values = [values]
        if not isinstance(values, list):
            values = []
        limit = max(1, min(int(spec.get('max_values', 12)), 20))
        result[dimension] = list(dict.fromkeys(
            normalized for value in values[:40]
            if (normalized := normalize_value(schema, dimension, value)) is not None
        ))[:limit]
    return result


def schema_text(schema: dict) -> str:
    return json.dumps(public_dimensions(schema), ensure_ascii=False, separators=(',', ':'))


def output_json_schema(schema: dict) -> dict:
    tag_properties = {key: {'type': 'array', 'items': {'type': 'string'}, 'maxItems': 20}
                      for key in schema['dimensions']}
    detail_item = {
        'type': 'object',
        'required': ['value', 'confidence', 'sources', 'evidence', 'inherited'],
        'properties': {
            'value': {'type': 'string'},
            'confidence': {'type': 'number', 'minimum': 0, 'maximum': 1},
            'sources': {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1},
            'evidence': {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1},
            'inherited': {'type': 'boolean'},
            'inherited_from': {'type': 'string'},
        },
    }
    return {
        'type': 'object', 'required': ['description', 'tags', 'tag_details'],
        'properties': {
            'description': {'type': 'string', 'minLength': 1},
            'tags': {'type': 'object', 'properties': tag_properties},
            'tag_details': {'type': 'object', 'properties': {
                key: {'type': 'array', 'items': detail_item} for key in schema['dimensions']
            }},
        },
    }
