"""Conservative LLM screening of newly discovered directory candidates."""

from __future__ import annotations

import json
import math
import secrets
import time
from pathlib import Path
from typing import Callable

from .config import Config
from .database import Database
from .llm_groups import group_completion, group_parallelism
from .llm_parallel import completed_batches
from .diagnostics import logger as diagnostic_logger
from .readers import bounded_sample_structure, sample_file
from .scanner import Node, ScanCancelled


SCREEN_RESPONSE_FORMAT = {
    'type': 'json_schema',
    'json_schema': {
        'name': 'scan_decisions',
        'schema': {
            'type': 'object',
            'properties': {'decisions': {
                'type': 'array',
                'items': {'type': 'object', 'properties': {
                    'path': {'type': 'string'},
                    'verdict': {'type': 'string', 'enum': ['keep', 'reject', 'uncertain']},
                    'confidence': {'type': 'number', 'minimum': 0, 'maximum': 1},
                    'reason': {'type': 'string'},
                }, 'required': ['path', 'verdict', 'confidence', 'reason'],
                    'additionalProperties': False},
            }},
            'required': ['decisions'],
            'additionalProperties': False,
        },
    },
}


def _score_response_format(items: list[dict]) -> dict:
    return {'type': 'json_schema', 'json_schema': {
        'name': 'scan_scores',
        'schema': {
            'type': 'object',
            'properties': {'scores': {
                'type': 'array',
                'items': {'type': 'object', 'properties': {
                    'id': {'type': 'integer', 'enum': [item['id'] for item in items]},
                    'score': {'type': 'number', 'minimum': 0, 'maximum': 1},
                }, 'required': ['id', 'score'], 'additionalProperties': False},
            }},
            'required': ['scores'],
            'additionalProperties': False,
        },
    }}


def _candidate_input(node: Node) -> dict | None:
    examples = []
    for sample_path in node.sample_paths[:2]:
        try:
            rows, _ = sample_file(Path(sample_path), limit=1, max_bytes=256 * 1024)
            if rows:
                record = bounded_sample_structure(rows[0], 900)
                examples.append({'file': Path(sample_path).name, 'record': record})
        except (OSError, ValueError, RuntimeError):
            continue
    if not examples:
        return None
    readme = ''
    if node.readme_path:
        try:
            with Path(node.readme_path).open('rb') as stream:
                readme = stream.read(1200).decode('utf-8', errors='replace')
        except OSError:
            pass
    return {'path': str(node.path), 'readme': readme, 'examples': examples,
            'formats': sorted(node.formats)}


def screen_candidates(db: Database, config: Config, user_id: int, group_id: int,
                      candidates: list[tuple[Node, str]], existing_paths: set[str],
                      progress: Callable[[int, int], None] | None = None,
                      cancelled: Callable[[], bool] | None = None,
                      concurrency: int | None = None,
                      prepare_progress: Callable[[int, int, int], None] | None = None
                      ) -> tuple[dict[str, str], int]:
    payloads = []
    total_candidates = len(candidates)
    last_prepare_report = time.monotonic()
    prepare_started = last_prepare_report
    read_seconds = 0.0
    slow_reads = 0
    max_read_seconds = 0.0
    read_count = 0
    if prepare_progress:
        prepare_progress(0, total_candidates, 0)
    for index, (node, source) in enumerate(candidates, 1):
        if cancelled and cancelled():
            raise ScanCancelled('用户已终止路径扫描')
        if source not in {'allow', 'allow_ancestor'} and str(node.path) not in existing_paths:
            read_started = time.monotonic()
            payload = _candidate_input(node)
            read_elapsed = time.monotonic() - read_started
            read_count += 1
            read_seconds += read_elapsed
            max_read_seconds = max(max_read_seconds, read_elapsed)
            if read_elapsed >= 1:
                slow_reads += 1
            if payload:
                payloads.append(payload)
        now = time.monotonic()
        if prepare_progress and (index == total_candidates or
                                 (index % 100 == 0 and now - last_prepare_report >= 1) or
                                 now - last_prepare_report >= 5):
            prepare_progress(index, total_candidates, len(payloads))
            diagnostic_logger.info(
                '路径扫描样本准备耗时 done=%s total=%s read_count=%s '
                'read_elapsed=%.1fs slow_reads_ge_1s=%s max_read=%.2fs elapsed=%.1fs',
                index, total_candidates, read_count, read_seconds, slow_reads,
                max_read_seconds, now - prepare_started)
            last_prepare_report = now
    rejected: dict[str, str] = {}
    failures = 0
    if progress:
        progress(0, len(payloads))
    def inspect(batch: list[dict]) -> tuple[dict[str, str], int]:
        if cancelled and cancelled():
            raise ScanCancelled('用户已停止路径扫描')
        batch_text = json.dumps(batch, ensure_ascii=False)
        if len(batch_text) > 32000:
            return {}, 1
        messages = [
            {'role': 'system', 'content': (
                '你是数据集目录审核助手。判断目录是否明显不是机器学习训练、微调或评测数据。'
                '只有有充分样本证据且置信度>=0.9时才标记 reject；不确定必须 uncertain。'
                '不要因内容是网页、代码、表格、问答或测试集就排除。只输出 JSON 对象 '
                '{"decisions":[{"path":"绝对路径","verdict":"keep|reject|uncertain",'
                '"confidence":0.0,"reason":"简短依据"}]}。'
            )},
            {'role': 'user', 'content': batch_text},
        ]
        batch_rejected: dict[str, str] = {}
        try:
            raw, _ = group_completion(db, config, user_id, group_id, messages,
                                      timeout_seconds=min(20, config.vllm_timeout_seconds),
                                      max_attempts=3,
                                      response_format=SCREEN_RESPONSE_FORMAT)
            if cancelled and cancelled():
                raise ScanCancelled('用户已终止路径扫描')
            if raw.startswith('```'):
                raw = raw.split('\n', 1)[-1].rsplit('```', 1)[0].strip()
            parsed = json.loads(raw)
            decisions = parsed.get('decisions') if isinstance(parsed, dict) else None
            if not isinstance(decisions, list):
                raise ValueError('LLM 检测结果格式无效')
            allowed = {item['path'] for item in batch}
            for decision in decisions:
                if not isinstance(decision, dict) or decision.get('path') not in allowed:
                    continue
                try:
                    confidence = float(decision.get('confidence', 0))
                except (TypeError, ValueError):
                    confidence = 0
                reason = str(decision.get('reason') or '').strip()[:500]
                if decision.get('verdict') == 'reject' and confidence >= 0.9 and reason:
                    batch_rejected[decision['path']] = reason
        except (RuntimeError, ValueError, TypeError):
            return {}, 1
        return batch_rejected, 0

    workers = group_parallelism(db, user_id, group_id, config.max_llm_concurrency,
                                concurrency) if payloads else 1
    batch_size = max(1, min(8, len(payloads) // workers))
    batches = [payloads[offset:offset + batch_size]
               for offset in range(0, len(payloads), batch_size)]
    done = 0
    for batch, (batch_rejected, batch_failures) in completed_batches(
            batches, workers, inspect, cancelled):
        rejected.update(batch_rejected)
        failures += batch_failures
        done += len(batch)
        if progress:
            progress(done, len(payloads))
    return rejected, failures


def score_dataset_directories(db: Database, config: Config, user_id: int, group_id: int,
                              nodes: list[Node],
                              progress: Callable[[int, int], None] | None = None,
                              cancelled: Callable[[], bool] | None = None,
                              concurrency: int | None = None) -> dict[str, float]:
    """Rank over-limit candidates with full path context and short response IDs."""
    identifiers: set[int] = set()
    path_by_id: dict[int, str] = {}
    payloads = []
    for node in nodes:
        if cancelled and cancelled():
            raise ScanCancelled('用户已终止路径扫描')
        identifier = secrets.randbelow(900_000) + 100_000
        while identifier in identifiers:
            identifier = secrets.randbelow(900_000) + 100_000
        identifiers.add(identifier)
        path_by_id[identifier] = str(node.path)
        payloads.append({'id': identifier, 'path': str(node.path),
                         'depth': node.depth, 'direct_data_files': node.direct_data_files,
                         'data_file_count': node.data_file_count, 'file_count': node.file_count,
                         'formats': sorted(node.formats),
                         'child_directories': [child.path.name for child in node.children[:12]]})
    if progress:
        progress(0, len(payloads))
    if not payloads:
        return {}
    workers = group_parallelism(db, user_id, group_id, config.max_llm_concurrency, concurrency)
    batches = [payloads[index:index + 4] for index in range(0, len(payloads), 4)]

    def evaluate(batch: list[dict]) -> dict[str, float]:
        if cancelled and cancelled():
            raise ScanCancelled('用户已终止路径扫描')
        def request(items: list[dict]) -> tuple[dict[int, float], str]:
            messages = [
                {'role': 'system', 'content': (
                    '你是数据集目录评分助手。依据完整路径中的目录名称和层级关系、文件数量、格式及子目录名称，'
                    '判断每个编号对应目录作为独立机器学习数据集或子集目录的可能性。'
                    '对结构性容器目录可给低分，但不因数据格式或学科而排除。'
                    '输入的 path 是重要判断依据；每个输入编号都必须返回一个 0 到 1 的 score。'
                    '回复只写编号和分数，不要重复路径。'
                    '只输出 JSON 对象：{"scores":[{"id":123456,"score":0.8}]}。')},
                {'role': 'user', 'content': json.dumps(items, ensure_ascii=False)},
            ]
            raw, _ = group_completion(db, config, user_id, group_id, messages,
                                      timeout_seconds=min(30, config.vllm_timeout_seconds),
                                      max_attempts=3,
                                      response_format=_score_response_format(items))
            if cancelled and cancelled():
                raise ScanCancelled('用户已终止路径扫描')
            content = raw.strip()
            if content.startswith('```'):
                content = content.split('\n', 1)[-1].rsplit('```', 1)[0].strip()
            try:
                parsed = json.loads(content)
                rows = parsed['scores']
                if not isinstance(rows, list):
                    raise ValueError('scores 不是列表')
            except (ValueError, TypeError, KeyError) as exc:
                return {}, f'JSON 格式无效: {type(exc).__name__}'
            allowed = {item['id'] for item in items}
            result: dict[int, float] = {}
            invalid = 0
            for row in rows:
                if not isinstance(row, dict):
                    invalid += 1
                    continue
                try:
                    identifier = int(row['id'])
                    raw_score = row['score']
                    if isinstance(raw_score, bool):
                        raise ValueError()
                    value = float(raw_score)
                except (KeyError, ValueError, TypeError):
                    invalid += 1
                    continue
                if identifier not in allowed or not math.isfinite(value) or not 0 <= value <= 1:
                    invalid += 1
                    continue
                result[identifier] = value
            return result, f'有效={len(result)}/{len(items)} 无效项={invalid}'

        def resolve(items: list[dict]) -> dict[int, float]:
            pending = list(items)
            collected: dict[int, float] = {}
            for attempt in range(2):
                if not pending:
                    break
                try:
                    received, detail = request(pending)
                except RuntimeError as exc:
                    received, detail = {}, f'请求失败: {type(exc).__name__}'
                collected.update(received)
                pending = [item for item in pending if item['id'] not in collected]
                if pending:
                    diagnostic_logger.warning('路径扫描 LLM 评分批次需重试 attempt=%s ids=%s %s',
                                              attempt + 1, [item['id'] for item in pending], detail)
            if pending and len(pending) > 1:
                midpoint = len(pending) // 2
                for part in (pending[:midpoint], pending[midpoint:]):
                    collected.update(resolve(part))
                pending = []
            if pending:
                identifier = pending[0]['id']
                diagnostic_logger.error('路径扫描 LLM 目录评分最终失败 id=%s path=%r reason=%s',
                                        identifier, path_by_id[identifier], detail)
                raise ValueError(f'LLM 目录评分多次重试仍无效：{path_by_id[identifier]}；已保留旧索引')
            return collected

        return {path_by_id[identifier]: value for identifier, value in resolve(batch).items()}

    scores: dict[str, float] = {}
    done = 0
    for batch, result in completed_batches(batches, workers, evaluate, cancelled):
        scores.update(result)
        done += len(batch)
        if progress:
            progress(done, len(payloads))
    return scores
