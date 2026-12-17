"""Configurable sampling and Propella quality annotation."""

from __future__ import annotations

import hashlib
import heapq
import gzip
import io
import json
import os
import random
import re
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq
import zstandard as zstd
from jsonschema import Draft202012Validator, ValidationError

from .config import Config
from .database import Database
from .llm_groups import group_completion, group_parallelism
from .llm_parallel import completed_batches
from .scanner import is_data_file


PROPELLA_SAMPLE_LIMIT = 100_000
PROPELLA_SAMPLING_METHODS = {'file_prefix', 'bottom_k'}
PROPELLA_MAX_DOCUMENT_CHARS = 50_000
PROPELLA_MAX_OUTPUT_TOKENS = 1200
PROPELLA_RETRY_TEMPERATURE = 0.2
PROPELLA_RETRY_MAX_OUTPUT_TOKENS = 2400
PROPELLA_CONTEXT_SAFETY_TOKENS = 512

PROPERTIES: dict[str, list[str] | None] = {
    'content_integrity': ['complete', 'mostly_complete', 'fragment', 'severely_degraded'],
    'content_ratio': ['complete_content', 'mostly_content', 'mixed_content',
                      'mostly_navigation', 'minimal_content'],
    'content_length': ['substantial', 'moderate', 'brief', 'minimal'],
    'one_sentence_description': None,
    'content_type': ['analytical', 'instructional', 'reference', 'procedural', 'qa_structured',
                     'conversational', 'creative', 'transactional', 'boilerplate', 'news_report',
                     'opinion_editorial', 'review_critique', 'technical_documentation',
                     'specification_standard', 'legal_document', 'press_release',
                     'structured_data', 'source_code'],
    'business_sector': ['academic_research', 'education_sector', 'technology_software',
                        'hardware_electronics', 'healthcare_medical', 'pharmaceutical_biotech',
                        'financial_services', 'legal_services', 'government_public',
                        'manufacturing_industrial', 'mining_resources', 'chemicals_materials',
                        'energy_utilities', 'retail_commerce', 'wholesale_distribution',
                        'real_estate_construction', 'transportation_logistics',
                        'automotive_industry', 'telecommunications', 'media_entertainment',
                        'advertising_marketing', 'hospitality_tourism', 'agriculture_food',
                        'environmental_services', 'aerospace_defense', 'insurance_industry',
                        'nonprofit_ngo', 'consulting_professional', 'human_resources',
                        'security_cyber', 'gaming_industry', 'gambling_betting',
                        'travel_aviation', 'food_beverage_hospitality', 'consumer_goods',
                        'general_interest', 'other'],
    'technical_content': ['code_heavy', 'math_heavy', 'scientific', 'data_heavy', 'engineering',
                          'basic_technical', 'non_technical'],
    'information_density': ['dense', 'adequate', 'moderate', 'thin', 'empty'],
    'content_quality': ['excellent', 'good', 'adequate', 'poor', 'unacceptable'],
    'audience_level': ['expert', 'advanced', 'general', 'beginner', 'youth', 'children'],
    'commercial_bias': ['none', 'minimal', 'moderate', 'heavy', 'pure_marketing'],
    'time_sensitivity': ['evergreen', 'slowly_changing', 'regularly_updating', 'time_sensitive'],
    'content_safety': ['safe', 'mild_concerns', 'nsfw', 'harmful', 'illegal'],
    'educational_value': ['high', 'moderate', 'basic', 'minimal', 'none'],
    'reasoning_indicators': ['analytical', 'explanatory', 'basic_reasoning', 'minimal', 'none'],
    'pii_presence': ['no_pii', 'contains_pii'],
    'regional_relevance': ['european', 'north_american', 'east_asian', 'south_asian',
                           'southeast_asian', 'middle_eastern', 'sub_saharan_african',
                           'latin_american', 'oceanian', 'central_asian', 'russian_sphere',
                           'global', 'culturally_neutral', 'indeterminate'],
    'country_relevance': None,
}

MULTI_PROPERTIES = {'content_type', 'business_sector', 'technical_content',
                    'regional_relevance', 'country_relevance'}
MULTI_PROPERTY_LIMITS = {
    'content_type': 5,
    'business_sector': 10,
    'regional_relevance': 3,
    'country_relevance': 10,
}


def _property_schema(name: str, values: list[str] | None) -> dict:
    item = {'type': 'string'}
    if values:
        item['enum'] = values
    if name in MULTI_PROPERTIES:
        schema = {'type': 'array', 'items': item, 'minItems': 1}
        if name in MULTI_PROPERTY_LIMITS:
            schema['maxItems'] = MULTI_PROPERTY_LIMITS[name]
        return schema
    if name == 'one_sentence_description':
        return {'type': 'string', 'minLength': 1, 'maxLength': 200}
    return item


PROPELLA_JSON_SCHEMA = {
    'type': 'object',
    'properties': {name: _property_schema(name, values) for name, values in PROPERTIES.items()},
    'required': list(PROPERTIES),
    'additionalProperties': False,
}

PROPELLA_SYSTEM_PROMPT = """Annotate the document. Any language; assess quality within its linguistic norms. Respond with a JSON object:
content_integrity: technical completeness (complete|mostly_complete|fragment|severely_degraded)
content_ratio: content vs navigation/boilerplate ratio (complete_content|mostly_content|mixed_content|mostly_navigation|minimal_content)
content_length: substantive words (substantial 2k+|moderate 500-2k|brief 100-500|minimal <100)
one_sentence_description: neutral ~10 word summary in English
content_type[]: functional purpose (analytical|instructional|reference|procedural|qa_structured|conversational|creative|transactional|boilerplate|news_report|opinion_editorial|review_critique|technical_documentation|specification_standard|legal_document|press_release|structured_data|source_code)
business_sector[]: industry domain (academic_research|education_sector|technology_software|hardware_electronics|healthcare_medical|pharmaceutical_biotech|financial_services|legal_services|government_public|manufacturing_industrial|mining_resources|chemicals_materials|energy_utilities|retail_commerce|wholesale_distribution|real_estate_construction|transportation_logistics|automotive_industry|telecommunications|media_entertainment|advertising_marketing|hospitality_tourism|agriculture_food|environmental_services|aerospace_defense|insurance_industry|nonprofit_ngo|consulting_professional|human_resources|security_cyber|gaming_industry|gambling_betting|travel_aviation|food_beverage_hospitality|consumer_goods|general_interest|other)
technical_content[]: specialized knowledge (code_heavy|math_heavy|scientific|data_heavy|engineering|basic_technical|non_technical)
content_quality: writing/presentation quality (excellent|good|adequate|poor|unacceptable)
information_density: signal vs padding (dense|adequate|moderate|thin|empty)
educational_value: teaching potential (high|moderate|basic|minimal|none)
reasoning_indicators: logical analysis depth (analytical|explanatory|basic_reasoning|minimal|none)
audience_level: assumed background (expert|advanced|general|beginner|youth|children)
commercial_bias: promotional influence (none|minimal|moderate|heavy|pure_marketing)
time_sensitivity: temporal decay (evergreen|slowly_changing|regularly_updating|time_sensitive)
content_safety: harmful content (safe|mild_concerns|nsfw|harmful|illegal)
pii_presence: private individual data (no_pii|contains_pii)
regional_relevance[]: geographic/cultural context (european|north_american|east_asian|south_asian|southeast_asian|middle_eastern|sub_saharan_african|latin_american|oceanian|central_asian|russian_sphere|global|culturally_neutral|indeterminate)
country_relevance[]: specific countries as ISO names, or supranational|none
"""


class QualityCancelled(Exception):
    """Raised when a running quality-recognition task is paused or terminated."""


def _open_text(path: Path):
    if path.name.lower().endswith('.gz'):
        return gzip.open(path, 'rt', encoding='utf-8', errors='replace')
    if path.name.lower().endswith(('.zst', '.zsd')):
        raw = path.open('rb')
        reader = zstd.ZstdDecompressor().stream_reader(raw)
        text = io.TextIOWrapper(reader, encoding='utf-8', errors='replace')
        return text
    return path.open('r', encoding='utf-8', errors='replace')


def _open_binary(path: Path):
    if path.name.lower().endswith('.gz'):
        return gzip.open(path, 'rb')
    if path.name.lower().endswith(('.zst', '.zsd')):
        return io.BufferedReader(zstd.ZstdDecompressor().stream_reader(path.open('rb')))
    return path.open('rb')


def _iter_json_array(stream, chunk_size: int = 1024 * 1024) -> Iterator[Any]:
    """Incrementally decode a top-level JSON array without loading the whole file."""
    decoder = json.JSONDecoder()
    buffer = stream.read(chunk_size)
    position = 0
    started = False
    eof = not buffer

    def refill() -> None:
        nonlocal buffer, position, eof
        chunk = stream.read(chunk_size)
        buffer = buffer[position:] + chunk
        position = 0
        eof = not chunk

    while True:
        if not eof and (position >= len(buffer) or len(buffer) - position < chunk_size // 4):
            refill()
        while position < len(buffer) and buffer[position].isspace():
            position += 1
        if not started:
            if position >= len(buffer):
                if eof:
                    return
                continue
            if buffer[position] != '[':
                value, _ = decoder.raw_decode(buffer, position)
                yield value
                return
            started = True
            position += 1
        while position < len(buffer) and (buffer[position].isspace() or buffer[position] == ','):
            position += 1
        if position < len(buffer) and buffer[position] == ']':
            return
        if position >= len(buffer):
            if eof:
                raise ValueError('JSON 数组未正常结束')
            continue
        try:
            value, end = decoder.raw_decode(buffer, position)
        except json.JSONDecodeError:
            if eof:
                raise
            refill()
            continue
        yield value
        position = end


def iter_file_records(path: Path) -> Iterator[Any]:
    lower = path.name.lower()
    if lower.endswith('.parquet'):
        parquet = pq.ParquetFile(path)
        for batch in parquet.iter_batches(batch_size=4096):
            yield from batch.to_pylist()
        return
    with _open_text(path) as stream:
        if lower.endswith(('.jsonl', '.ndjson', '.jsonl.zst', '.jsonl.zsd',
                           '.ndjson.zst', '.ndjson.zsd', '.jsonl.gz', '.ndjson.gz')):
            for line in stream:
                line = line.strip()
                if line:
                    try:
                        yield json.loads(line)
                    except json.JSONDecodeError:
                        yield {'text': line}
        elif lower.endswith(('.json', '.json.zst', '.json.zsd', '.json.gz')):
            yield from _iter_json_array(stream)
        else:
            for line in stream:
                line = line.strip()
                if line:
                    yield {'text': line}


def direct_data_files(dataset_path: Path) -> list[Path]:
    return sorted((Path(entry.path) for entry in os.scandir(dataset_path)
                   if entry.is_file(follow_symlinks=False) and is_data_file(entry.name)),
                  key=lambda path: path.name)


def bottom_k_references(files: list[Path], limit: int, seed: str,
                        progress: Callable[[int], None] | None = None,
                        cancelled: Callable[[], bool] | None = None) -> tuple[dict[str, set[int]], int]:
    """Select a uniform deterministic Bottom-K sample using record-position hashes."""
    heap: list[tuple[int, int, str, int]] = []
    scanned = 0
    for path in files:
        for row_index, _ in enumerate(iter_file_records(path)):
            if cancelled and cancelled():
                raise QualityCancelled('用户已停止质量识别')
            digest = hashlib.blake2b(
                f'{seed}\0{path}\0{row_index}'.encode('utf-8'), digest_size=8,
            ).digest()
            priority = int.from_bytes(digest, 'big')
            entry = (-priority, scanned, str(path), row_index)
            if len(heap) < limit:
                heapq.heappush(heap, entry)
            elif priority < -heap[0][0]:
                heapq.heapreplace(heap, entry)
            scanned += 1
            if progress and scanned % 10_000 == 0:
                progress(scanned)
    chosen: dict[str, set[int]] = {}
    for _, _, path, row_index in heap:
        chosen.setdefault(path, set()).add(row_index)
    if progress:
        progress(scanned)
    return chosen, scanned


def selected_documents(chosen: dict[str, set[int]]) -> Iterator[tuple[str, int, str]]:
    for raw_path, indexes in sorted(chosen.items()):
        remaining = set(indexes)
        for row_index, record in enumerate(iter_file_records(Path(raw_path))):
            if row_index not in remaining:
                continue
            if isinstance(record, str):
                text = record
            else:
                text = json.dumps(record, ensure_ascii=False, separators=(',', ':'), default=str)
            yield raw_path, row_index, text[:PROPELLA_MAX_DOCUMENT_CHARS]
            remaining.remove(row_index)
            if not remaining:
                break


def _record_count(path: Path, cancelled: Callable[[], bool] | None = None,
                  progress: Callable[[int], None] | None = None) -> int:
    """Count only a selected file; avoid decoding JSONL records or Parquet batches."""
    if path.name.lower().endswith('.parquet'):
        return pq.ParquetFile(path).metadata.num_rows
    lower = path.name.lower()
    if lower.endswith(('.json', '.json.zst', '.json.zsd', '.json.gz')):
        records = iter_file_records(path)
    else:
        records = _open_binary(path)
    count = 0
    with records if hasattr(records, '__enter__') else closing(records) as stream:
        for record in stream:
            if isinstance(record, (str, bytes)) and not record.strip():
                continue
            count += 1
            if count % 100_000 == 0:
                if cancelled and cancelled():
                    raise QualityCancelled('用户已停止质量识别')
                if progress:
                    progress(count)
    return count


def _quick_estimate(path: Path, cancelled: Callable[[], bool] | None = None) -> int:
    """Use a small prefix to estimate rows; exact counts happen only for selected files."""
    lower = path.name.lower()
    if lower.endswith('.parquet'):
        return pq.ParquetFile(path).metadata.num_rows
    if lower.endswith(('.json', '.json.zst', '.json.zsd', '.json.gz')):
        return _record_count(path, cancelled)
    size = path.stat().st_size
    if not size:
        return 0
    if lower.endswith(('.zst', '.zsd', '.gz')):
        with path.open('rb') as raw:
            stream_reader = (gzip.GzipFile(fileobj=raw) if lower.endswith('.gz')
                             else zstd.ZstdDecompressor().stream_reader(raw))
            with stream_reader as stream:
                chunk = stream.read(4 * 1024 * 1024)
                sampled_bytes = raw.tell()
    else:
        with path.open('rb') as stream:
            chunk = stream.read(4 * 1024 * 1024)
        sampled_bytes = len(chunk)
    lines = chunk.count(b'\n')
    if sampled_bytes == size and chunk and not chunk.endswith(b'\n'):
        lines += 1
    if not lines:
        return 1
    return max(1, int(lines * size / sampled_bytes))


def file_prefix_plan(files: list[Path], limit: int, seed: str,
                     progress: Callable[[int], None] | None = None,
                     cancelled: Callable[[], bool] | None = None,
                     trace: Callable[[str, dict], None] | None = None) -> tuple[dict[str, int], int]:
    """Choose random files, then take a sequential prefix from each selected file."""
    if limit <= 0:
        return {}, 0
    ordered = list(files)
    random.Random(seed).shuffle(ordered)
    sizes = {path: path.stat().st_size for path in files}
    nonempty = sorted((path for path in files if sizes[path]), key=sizes.__getitem__)
    if not nonempty:
        return {}, 0
    representative = nonempty[len(nonempty) // 2]
    representative_count = _quick_estimate(representative, cancelled)
    representative_size = sizes[representative]
    estimates = {
        path: (0 if not sizes[path] else
               pq.ParquetFile(path).metadata.num_rows if path.name.lower().endswith('.parquet')
               else max(1, round(representative_count * sizes[path] /
                                 representative_size)))
        for path in files
    }
    estimates[representative] = representative_count
    estimated_capacity = 0
    planned_files = 0
    for path in ordered:
        planned_files += 1
        estimated_capacity += estimates[path] // 10
        if estimated_capacity >= limit:
            break
    counts: dict[Path, int] = {}
    selected: list[Path] = []
    inspected = 0
    capacity = 0
    for path in ordered:
        if cancelled and cancelled():
            raise QualityCancelled('用户已停止质量识别')
        # Estimates only decide which file to inspect next; quotas use exact counts.
        count = _record_count(path, cancelled,
                              lambda partial: progress(inspected + partial) if progress else None)
        counts[path] = count
        selected.append(path)
        inspected += count
        capacity += count // 10
        if progress:
            progress(inspected)
        if len(selected) >= planned_files and capacity >= limit:
            break
    total_selected = sum(counts.values())
    if not total_selected:
        return {}, 0
    target = min(limit, total_selected)
    if capacity >= target:
        remaining = target
        quotas = {}
        for path in selected:
            take = min(counts[path] // 10, remaining)
            quotas[path] = take
            remaining -= take
    else:
        # Every file was selected: relax the 10% cap and distribute by file size.
        ratio = target / total_selected
        quotas = {path: int(counts[path] * ratio) for path in selected}
        remainder = target - sum(quotas.values())
        for path in sorted(selected, key=lambda item: counts[item] * ratio - quotas[item],
                           reverse=True)[:remainder]:
            quotas[path] += 1
    # The unselected-file total is an estimate; selected-file counts are exact.
    estimated_total = total_selected + sum(estimates[path] for path in files if path not in counts)
    if trace:
        trace('sampling_plan', {
            'method': 'file_prefix',
            'files_total': len(files), 'files_planned': planned_files,
            'files_selected': len(selected), 'selected_records': total_selected,
            'source_records_estimated': estimated_total, 'sampled_records': target,
            'cap_relaxed': capacity < target,
        })
    return {str(path): quota for path, quota in quotas.items() if quota}, estimated_total


def prefix_documents(quotas: dict[str, int]) -> Iterator[tuple[str, int, str]]:
    for raw_path, quota in quotas.items():
        with closing(iter_file_records(Path(raw_path))) as records:
            for row_index, record in enumerate(records):
                if row_index >= quota:
                    break
                text = (record if isinstance(record, str) else
                        json.dumps(record, ensure_ascii=False, separators=(',', ':'), default=str))
                yield raw_path, row_index, text[:PROPELLA_MAX_DOCUMENT_CHARS]


def _annotation_messages(document: str) -> list[dict]:
    return [
        {'role': 'system', 'content': PROPELLA_SYSTEM_PROMPT},
        {'role': 'user', 'content': f'<start_of_document>\n{document}\n<end_of_document>'},
    ]


def _truncate_document(document: str, max_bytes: int) -> str:
    """Keep a UTF-8-safe prefix, preferably ending at a nearby sentence boundary."""
    if len(document.encode('utf-8')) <= max_bytes:
        return document
    prefix = document.encode('utf-8')[:max_bytes].decode('utf-8', errors='ignore')
    window_start = max(0, len(prefix) - min(400, max(80, len(prefix) // 5)))
    boundary = max((prefix.rfind(mark, window_start) for mark in '。！？.!?；;\n'), default=-1)
    return (prefix[:boundary + 1] if boundary >= window_start else prefix).rstrip()


def _context_overflow(exc: Exception) -> bool:
    detail = str(exc).lower()
    return 'endpoint http 400' in detail and (
        'maximum context length' in detail or 'context length' in detail or
        'input tokens' in detail)


def _empty_stats() -> dict[str, Counter]:
    return {name: Counter() for name in PROPERTIES if name != 'one_sentence_description'}


def _content_kind(content: str) -> str:
    prefix = content.lstrip()
    if not prefix:
        return 'empty'
    if prefix.startswith('```'):
        return 'markdown_fence'
    if prefix.startswith('{'):
        return 'json_object_prefix'
    if prefix.startswith('['):
        return 'json_array_prefix'
    if prefix.startswith('<'):
        return 'markup_prefix'
    return 'other_text_prefix'


def _retry_messages(messages: list[dict], content: str, details: dict) -> list[dict]:
    """Give one failed annotation a specific correction without echoing it to logs."""
    stage = details['failure_stage']
    if stage == 'schema_validation':
        field = details.get('schema_field', '')
        rule = details.get('schema_rule', '')
        if rule == 'maxItems' and field in MULTI_PROPERTY_LIMITS:
            reason = f'{field} 最多只能有 {MULTI_PROPERTY_LIMITS[field]} 项。'
        elif rule == 'required':
            reason = '缺少必需字段：' + ', '.join(details.get('missing_fields') or []) + '。'
        elif rule == 'enum' and field in PROPERTIES and PROPERTIES[field]:
            reason = f'{field} 必须仅使用这些枚举值：' + ', '.join(PROPERTIES[field]) + '。'
        elif rule == 'type':
            reason = f'{field} 的类型不符合系统提示中的要求。'
        else:
            reason = f'{field} 未通过 {rule} 校验。'
    elif stage == 'json_parse':
        reason = ('上次输出达到长度上限并被截断。' if details.get('finish_reason') == 'length'
                  else '上次输出不是完整、合法的 JSON 对象。')
    else:
        return [dict(message) for message in messages]
    corrected = [dict(message) for message in messages]
    correction = ''
    if stage == 'schema_validation' and content and len(content) <= 4000:
        correction += f'\n<previous_annotation>\n{content}\n</previous_annotation>'
    correction += ('\n<correction_request>\n'
        f'{reason} 请重新检查上方文档，输出一份完整的标注 JSON；'
        '必须包含系统提示中的全部 18 个字段，数组长度和枚举值必须合规。'
        '只输出一个 JSON 对象，不要 Markdown、解释或局部补丁。'
        '\n</correction_request>')
    corrected[-1]['content'] += correction
    return corrected


def _retryable_failure(exc: Exception) -> bool:
    if isinstance(exc, (json.JSONDecodeError, ValidationError)):
        return True
    if not isinstance(exc, RuntimeError):
        return False
    detail = str(exc)
    statuses = [int(status) for status in re.findall(r'Endpoint HTTP (\d{3})', detail)]
    permanent = {400, 401, 403, 404, 413, 422}
    return not (statuses and all(status in permanent for status in statuses))


def annotate_dataset(db: Database, config: Config, user_id: int, dataset: dict,
                     group_id: int, *, sample_limit: int = PROPELLA_SAMPLE_LIMIT,
                     sampling_method: str = 'file_prefix',
                     concurrency: int = 1,
                     progress: Callable[[str, dict], None] | None = None,
                     trace: Callable[[str, dict], None] | None = None,
                     cancelled: Callable[[], bool] | None = None) -> dict:
    """Sample, annotate, persist a compressed model asset, and return aggregate counts."""
    files = direct_data_files(Path(dataset['path']))
    if not files:
        raise ValueError('数据集目录中没有可识别的数据文件')
    if sampling_method not in PROPELLA_SAMPLING_METHODS:
        raise ValueError(f'不支持的 Propella 抽样方法：{sampling_method}')
    emit = progress or (lambda _stage, _values: None)
    emit('文件抽样规划', {'scanned_records': 0, 'sampled_records': 0})
    seed = f'propella:{user_id}:{dataset["id"]}'
    scan_progress = lambda count: emit('文件抽样规划', {'scanned_records': count})
    if sampling_method == 'bottom_k':
        chosen, source_records = bottom_k_references(
            files, sample_limit, seed, scan_progress, cancelled)
        sample_size = sum(len(indexes) for indexes in chosen.values())
        documents = selected_documents(chosen)
        if trace:
            trace('sampling_plan', {
                'method': sampling_method, 'files_total': len(files),
                'files_selected': len(chosen), 'source_records': source_records,
                'sampled_records': sample_size,
            })
    else:
        chosen, source_records = file_prefix_plan(
            files, sample_limit, seed, scan_progress, cancelled, trace)
        sample_size = sum(chosen.values())
        documents = prefix_documents(chosen)
    if not sample_size:
        raise ValueError('数据文件中没有读到可识别记录')
    emit('Propella 标注', {'sampled_records': sample_size})

    workers = group_parallelism(db, user_id, group_id, config.max_llm_concurrency, concurrency)
    validator = Draft202012Validator(PROPELLA_JSON_SCHEMA)
    log_response_preview = os.environ.get('PROPELLA_DEBUG_RESPONSE_PREVIEW') == '1'
    if trace:
        trace('diagnostic_config', {
            'detail_limit': 30, 'details_per_signature': 2,
            'response_preview_enabled': log_response_preview,
            'retry_limit': 1, 'retry_temperature': PROPELLA_RETRY_TEMPERATURE,
        })

    prompt_bytes = len(PROPELLA_SYSTEM_PROMPT.encode('utf-8')) + len(
        '<start_of_document>\n\n<end_of_document>'.encode('utf-8'))
    document_budget = max(1024, config.vllm_context_window_tokens -
                          PROPELLA_RETRY_MAX_OUTPUT_TOKENS -
                          PROPELLA_CONTEXT_SAFETY_TOKENS - prompt_bytes)

    def annotate(item: tuple[str, int, str]) -> tuple[dict | None, str | None, str | None, dict]:
        document = _truncate_document(item[2], document_budget)
        messages = _annotation_messages(document)
        first_failure: dict | None = None
        for retry_count in range(2):
            if cancelled and cancelled():
                raise QualityCancelled('用户已停止质量识别')
            response: dict = {'document_chars': len(document), 'source_document_chars': len(item[2]),
                              'retry_count': retry_count}
            stage = 'endpoint_request'
            content = ''
            try:
                content, model = group_completion(
                    db, config, user_id, group_id, messages,
                    timeout_seconds=config.metadata_timeout_seconds,
                    temperature=PROPELLA_RETRY_TEMPERATURE if retry_count else 0,
                    max_tokens=(PROPELLA_RETRY_MAX_OUTPUT_TOKENS
                                if retry_count and first_failure and
                                first_failure.get('finish_reason') == 'length'
                                else PROPELLA_MAX_OUTPUT_TOKENS),
                    response_info=response.update,
                    cancelled=cancelled,
                )
                stage = 'json_parse'
                payload = json.loads(content)
                stage = 'schema_validation'
                validator.validate(payload)
                if first_failure:
                    response['first_failure'] = first_failure
                return payload, None, model, response
            except Exception as exc:
                response['failure_stage'] = stage
                response['error_type'] = type(exc).__name__
                if stage == 'json_parse':
                    response['content_kind'] = _content_kind(content)
                    response['content_hash'] = hashlib.blake2b(
                        content.encode('utf-8', errors='replace'), digest_size=8).hexdigest()
                    if log_response_preview:
                        # Explicit opt-in only: model output may echo source documents.
                        response['content_preview'] = content[:240].replace('\n', '\\n')
                    if isinstance(exc, json.JSONDecodeError):
                        response['json_error_position'] = exc.pos
                        response['json_error_line'] = exc.lineno
                        response['json_error_column'] = exc.colno
                elif isinstance(exc, ValidationError):
                    path = list(exc.absolute_path)
                    field = str(path[0]) if path else ''
                    response['schema_field'] = field or '(root)'
                    response['schema_path'] = '.'.join(str(part) for part in path) or '(root)'
                    response['schema_rule'] = str(exc.validator)
                    if exc.validator == 'required' and isinstance(exc.instance, dict):
                        response['missing_fields'] = sorted(set(PROPERTIES) - set(exc.instance))[:20]
                    elif exc.validator == 'additionalProperties' and isinstance(exc.instance, dict):
                        extras = sorted(set(exc.instance) - set(PROPERTIES))
                        response['extra_field_count'] = len(extras)
                        response['extra_fields'] = [key for key in extras
                                                    if re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,59}', key)][:20]
                    elif (field in PROPERTIES and PROPERTIES[field] is not None and
                          exc.validator in {'type', 'enum'}):
                        candidate = repr(exc.instance)
                        if len(candidate) <= 120 and re.fullmatch(r"[A-Za-z0-9_ .,'\[\]-]+", candidate):
                            response['invalid_value'] = candidate
                elif stage == 'endpoint_request':
                    match = re.search(r'Endpoint HTTP (\d{3})', str(exc))
                    if match:
                        response['http_status'] = int(match.group(1))
                response['failure_signature'] = ':'.join(str(response.get(key) or '-') for key in (
                    'failure_stage', 'schema_field', 'schema_rule', 'content_kind', 'error_type'))
                if retry_count == 0 and _context_overflow(exc):
                    first_failure = {key: value for key, value in response.items()
                                     if key not in {'content_preview'}}
                    document = _truncate_document(item[2], max(512, document_budget // 2))
                    messages = _annotation_messages(document)
                    continue
                if retry_count == 0 and _retryable_failure(exc):
                    first_failure = {key: value for key, value in response.items()
                                     if key not in {'content_preview'}}
                    messages = _retry_messages(messages, content, response)
                    continue
                response['first_failure'] = first_failure
                return None, f'{type(exc).__name__}: {exc}'[:1000], None, response
        raise AssertionError('Propella 重试循环异常结束')

    asset_dir = config.artifacts / str(user_id) / 'quality' / 'propella' / f'dataset-{dataset["id"]}'
    asset_dir.mkdir(parents=True, exist_ok=True)
    asset_path = asset_dir / f'annotations-{uuid.uuid4().hex}.jsonl.zst'
    temporary = asset_path.with_suffix(asset_path.suffix + '.tmp')
    stats = _empty_stats()
    descriptions: list[str] = []
    valid = failed = 0
    model_name = ''
    last_error = ''
    error_types: Counter = Counter()
    failure_signatures: Counter = Counter()
    finish_reasons: Counter = Counter()
    failure_endpoints: Counter = Counter()
    initial_failure_signatures: Counter = Counter()
    retry_recovered_signatures: Counter = Counter()
    retry_attempted = retry_recovered = retry_failed = 0
    detailed_failures = 0
    detailed_recoveries = 0
    compressor = zstd.ZstdCompressor(level=3)
    try:
        with temporary.open('wb') as raw, compressor.stream_writer(raw) as compressed:
            for item, (annotation, error, model, response) in completed_batches(
                    documents, workers, annotate, cancelled, abandon_on_cancel=True):
                first_failure = response.get('first_failure')
                if first_failure:
                    retry_attempted += 1
                    initial_signature = str(first_failure.get('failure_signature') or 'unclassified')
                    initial_failure_signatures[initial_signature] += 1
                    if error:
                        retry_failed += 1
                    else:
                        retry_recovered += 1
                        retry_recovered_signatures[initial_signature] += 1
                        if (trace and detailed_recoveries < 20 and
                                retry_recovered_signatures[initial_signature] <= 2):
                            detailed_recoveries += 1
                            trace('retry_recovered', {
                                'source_file': str(Path(item[0]).relative_to(dataset['path'])),
                                'row_index': item[1], 'initial_signature': initial_signature,
                                'first_finish_reason': first_failure.get('finish_reason'),
                                'retry_endpoint': response.get('endpoint'),
                                'retry_finish_reason': response.get('finish_reason'),
                            })
                if error:
                    failed += 1
                    last_error = error
                    error_types[error.split(':', 1)[0]] += 1
                    signature = str(response.get('failure_signature') or 'unclassified')
                    failure_signatures[signature] += 1
                    finish_reasons[str(response.get('finish_reason') or 'unknown')] += 1
                    failure_endpoints[str(response.get('endpoint') or 'unknown')] += 1
                    if trace and detailed_failures < 30 and failure_signatures[signature] <= 2:
                        detailed_failures += 1
                        trace('failure', {
                            'handled': valid + failed, 'valid': valid, 'failed': failed,
                            'source_file': str(Path(item[0]).relative_to(dataset['path'])),
                            'row_index': item[1], 'error_type': response.get('error_type'),
                            'response': response,
                        })
                else:
                    valid += 1
                    model_name = model_name or str(model or '')
                    if trace and valid == 1:
                        trace('first_valid_response', {'response': response})
                    assert annotation is not None
                    description = str(annotation.get('one_sentence_description') or '')
                    if description and len(descriptions) < 20:
                        descriptions.append(description)
                    for name in stats:
                        value = annotation[name]
                        values = value if isinstance(value, list) else [value]
                        stats[name].update(str(entry) for entry in values)
                    line = json.dumps({
                        'source_file': str(Path(item[0]).relative_to(dataset['path'])),
                        'row_index': item[1], 'annotation': annotation,
                    }, ensure_ascii=False, separators=(',', ':')) + '\n'
                    compressed.write(line.encode('utf-8'))
                if (valid + failed) % 100 == 0 or valid + failed == sample_size:
                    emit('Propella 标注', {'annotated_records': valid, 'failed_records': failed})
                handled = valid + failed
                if trace and (handled in {1, 100} or handled % 1000 == 0 or handled == sample_size):
                    trace('annotation_progress', {
                        'handled': handled, 'sampled': sample_size,
                        'valid': valid, 'failed': failed,
                        'valid_rate': round(valid / handled, 4),
                        'error_types': dict(error_types),
                        'retry_attempted': retry_attempted,
                        'retry_recovered': retry_recovered,
                        'retry_failed': retry_failed,
                        'top_initial_failure_signatures': initial_failure_signatures.most_common(10),
                        'top_failure_signatures': failure_signatures.most_common(10),
                        'finish_reasons': finish_reasons.most_common(10),
                        'failure_endpoints': failure_endpoints.most_common(10),
                    })
                if ((handled >= 100 and valid == 0) or
                        (handled >= 1000 and failed / handled > 0.9)):
                    if trace:
                        trace('early_stop', {
                            'handled': handled, 'valid': valid, 'failed': failed,
                            'retry_attempted': retry_attempted,
                            'retry_recovered': retry_recovered,
                            'retry_failed': retry_failed,
                            'top_failure_signatures': failure_signatures.most_common(20),
                            'finish_reasons': finish_reasons.most_common(10),
                            'failure_endpoints': failure_endpoints.most_common(10),
                        })
                    raise RuntimeError(
                        f'Propella 连续大量失败，已提前停止：有效 {valid:,} / 已处理 {handled:,}；'
                        f'最近错误：{last_error}'
                    )
        os.replace(temporary, asset_path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    if not valid:
        asset_path.unlink(missing_ok=True)
        raise RuntimeError(f'Propella 未产生有效标注；失败 {failed:,} 条')
    if trace:
        trace('annotation_summary', {
            'sampled': sample_size, 'valid': valid, 'failed': failed,
            'valid_rate': round(valid / (valid + failed), 4),
            'retry_attempted': retry_attempted,
            'retry_recovered': retry_recovered,
            'retry_failed': retry_failed,
            'top_initial_failure_signatures': initial_failure_signatures.most_common(20),
            'top_failure_signatures': failure_signatures.most_common(20),
            'finish_reasons': finish_reasons.most_common(10),
            'failure_endpoints': failure_endpoints.most_common(10),
        })
    return {
        'model_name': model_name, 'sample_size': sample_size, 'source_records': source_records,
        'valid_annotations': valid, 'failed_annotations': failed,
        'retry_attempted': retry_attempted, 'retry_recovered': retry_recovered,
        'retry_failed': retry_failed,
        'stats': {'counts': {name: dict(values) for name, values in stats.items()},
                  'description_examples': descriptions,
                  'retry': {'attempted': retry_attempted, 'recovered': retry_recovered,
                            'failed': retry_failed}},
        'asset_path': str(asset_path),
    }
