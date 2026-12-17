"""Bounded text preview and sample readers for NFS-backed files."""

from __future__ import annotations

import io
import json
import gzip
import random
from pathlib import Path
from typing import Any

from .scanner import format_of, is_data_file, is_under


def compact(value: Any, max_chars: int = 3200, depth: int = 0) -> Any:
    if depth >= 5:
        return {'type': type(value).__name__, 'truncated': True}
    if isinstance(value, str):
        if len(value) > max_chars:
            # Retain both ends of a large field; never let a huge string dominate a sample.
            side = min(max(1, (len(value) + 9) // 10), max(1, (max_chars - 120) // 2))
            return {'type': 'str', 'head': value[:side], 'tail': value[-side:],
                    'length': len(value), 'truncated': True}
        return value
    if isinstance(value, bytes):
        return {'type': 'bytes', 'length': len(value)}
    if isinstance(value, list):
        items = [compact(item, max_chars, depth + 1) for item in value[:30]]
        return {'type': 'list', 'items': items, 'length': len(value), 'truncated': True} if len(value) > 30 else items
    if isinstance(value, dict):
        result = {str(key): compact(item, max_chars, depth + 1) for key, item in list(value.items())[:40]}
        if len(value) > 40:
            result['__truncated_fields__'] = len(value) - 40
        return result
    try:
        json.dumps(value)
    except (TypeError, ValueError):
        return str(value)
    return value


def bounded_sample_structure(value: Any, max_chars: int) -> Any:
    """Fit an oversized sample into a prompt without turning objects into text."""
    value = json.loads(json.dumps(value, ensure_ascii=False, default=str))
    if len(json.dumps(value, ensure_ascii=False)) <= max_chars:
        return value
    if not isinstance(value, (dict, list)):
        return {'type': type(value).__name__, 'truncated': True}
    kept = {} if isinstance(value, dict) else []
    omitted = 0
    entries = value.items() if isinstance(value, dict) else enumerate(value)
    for key, item in entries:
        short = item[:40] if isinstance(item, str) else item
        candidate = {**kept, key: short} if isinstance(kept, dict) else [*kept, short]
        if len(json.dumps(candidate, ensure_ascii=False, default=str)) > max_chars:
            short = {'type': type(item).__name__, 'truncated': True}
            candidate = ({**kept, key: short} if isinstance(kept, dict)
                         else [*kept, short])
        if len(json.dumps(candidate, ensure_ascii=False, default=str)) > max_chars:
            omitted += 1
            continue
        kept = candidate
    if omitted:
        candidate = ({**kept, '__truncated_fields__': omitted} if isinstance(kept, dict)
                     else [*kept, '[其余元素已截断]'])
        if len(json.dumps(candidate, ensure_ascii=False, default=str)) <= max_chars:
            kept = candidate
    return kept


def _lines(path: Path, max_bytes: int):
    if path.name.lower().endswith('.gz'):
        with gzip.open(path, 'rt', encoding='utf-8', errors='replace') as text:
            consumed = 0
            while True:
                line = text.readline(min(65536, max_bytes - consumed + 1))
                if not line:
                    break
                consumed += len(line.encode('utf-8', errors='replace'))
                if consumed > max_bytes:
                    break
                yield line
        return
    if path.name.lower().endswith(('.zst', '.zsd')):
        try:
            import zstandard
        except ImportError as exc:
            raise RuntimeError('请安装 zstandard 以读取压缩样本') from exc
        with path.open('rb') as raw, zstandard.ZstdDecompressor().stream_reader(raw) as stream:
            with io.TextIOWrapper(stream, encoding='utf-8', errors='replace') as text:
                consumed = 0
                while True:
                    line = text.readline(min(65536, max_bytes - consumed + 1))
                    if not line:
                        break
                    consumed += len(line.encode('utf-8', errors='replace'))
                    if consumed > max_bytes:
                        break
                    yield line
    else:
        with path.open('r', encoding='utf-8', errors='replace') as handle:
            consumed = 0
            while True:
                line = handle.readline(min(65536, max_bytes - consumed + 1))
                if not line:
                    break
                consumed += len(line.encode('utf-8', errors='replace'))
                if consumed > max_bytes:
                    break
                yield line


def sample_file(path: Path, limit: int = 8, seed: int | None = None,
                max_bytes: int = 16 * 1024 * 1024,
                compact_chars: int = 3200) -> tuple[list[Any], str]:
    """Return bounded examples and a plain-language sampling scope."""
    if not path.is_file() or not is_data_file(path.name):
        return [], '不支持的样本格式'
    rng = random.Random(seed)
    kind = format_of(path.name)
    if kind == 'parquet':
        try:
            import pyarrow.parquet as pq
        except ImportError as exc:
            raise RuntimeError('请安装 pyarrow 以读取 Parquet') from exc
        parquet = pq.ParquetFile(path)
        if parquet.num_row_groups == 0:
            return [], '文件没有 Row Group'
        group_ids = list(range(parquet.num_row_groups))
        rng.shuffle(group_ids)
        samples = []
        for group_id in group_ids[:min(len(group_ids), 8)]:
            for batch in parquet.iter_batches(batch_size=min(256, max(limit * 2, 16)), row_groups=[group_id]):
                rows = batch.to_pylist()
                rng.shuffle(rows)
                samples.extend(compact(row, compact_chars) for row in rows[:max(1, limit // min(len(group_ids), 8))])
                break
            if len(samples) >= limit:
                break
        return samples[:limit], f'从 {min(len(group_ids), 8)} 个 Row Group 抽样；非全文件均匀随机'
    if kind in {'jsonl', 'ndjson'} and path.stat().st_size > max_bytes:
        size = path.stat().st_size
        rows = []
        with path.open('rb') as handle:
            for _ in range(min(limit * 4, 400)):
                offset = rng.randrange(max(size - 1, 1))
                handle.seek(offset)
                if offset:
                    handle.readline()
                raw = handle.readline(min(max_bytes // max(limit, 1), 65536))
                try:
                    item = json.loads(raw)
                    rows.append(compact(item, compact_chars))
                except (ValueError, UnicodeDecodeError):
                    continue
                if len(rows) >= limit:
                    break
        if not rows:
            for line in _lines(path, min(max_bytes, 2 * 1024 * 1024)):
                try:
                    rows.append(compact(json.loads(line), compact_chars))
                except ValueError:
                    continue
                if len(rows) >= limit:
                    break
            if rows:
                return rows, '随机定位未命中完整记录；回退读取文件前部最多 2 MiB（非均匀抽样）'
        return rows, '按文件字节位置随机定位；长行获得样本的概率较高'
    if kind in {'jsonl', 'ndjson', 'jsonl.zst', 'jsonl.zsd', 'ndjson.zst', 'ndjson.zsd', 'jsonl.gz', 'ndjson.gz', 'txt', 'txt.zst', 'txt.zsd', 'txt.gz'}:
        rows = []
        count = 0
        for line in _lines(path, max_bytes):
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line) if kind.startswith(('jsonl', 'ndjson')) else {'text': line}
            except ValueError:
                continue
            count += 1
            if len(rows) < limit:
                rows.append(compact(item, compact_chars))
            else:
                position = rng.randrange(count)
                if position < limit:
                    rows[position] = compact(item, compact_chars)
        return rows, f'对前 {max_bytes // (1024 * 1024)} MiB 解压/文本内容进行蓄水池抽样'
    if kind in {'json', 'json.zst', 'json.zsd', 'json.gz'}:
        if path.stat().st_size > max_bytes:
            return [], '大型 JSON 单文件暂不提供随机抽样；建议转换为 JSONL/Parquet'
        if kind.endswith(('.zst', '.zsd', '.gz')):
            if not kind.endswith('.gz'):
                try:
                    import zstandard
                except ImportError as exc:
                    raise RuntimeError('请安装 zstandard 以读取压缩样本') from exc
            with path.open('rb') as handle:
                content = (gzip.GzipFile(fileobj=handle).read(max_bytes + 1)
                           if kind.endswith('.gz') else
                           zstandard.ZstdDecompressor().stream_reader(handle).read(max_bytes + 1))
            if len(content) > max_bytes:
                return [], '解压内容超过抽样上限'
            payload = content
        else:
            payload = path.read_bytes()
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            rows = []
            for line in payload.splitlines():
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
            if rows:
                return [compact(item, compact_chars) for item in rng.sample(rows, min(limit, len(rows)))], 'JSON 文件含逐行对象，按 JSONL 抽样'
            raise
        if isinstance(data, list):
            return [compact(item, compact_chars) for item in rng.sample(data, min(limit, len(data)))], '从 JSON 数组随机抽样'
        return [compact(data, compact_chars)], 'JSON 对象预览'
    return [], '不支持的样本格式'


def sample_dataset(dataset: dict, limit: int = 8, seed: int | None = None) -> dict:
    paths = [Path(p) for p in json.loads(dataset['sample_paths'])]
    rng = random.Random(seed)
    rng.shuffle(paths)
    records = []
    scopes = []
    for path in paths[:min(8, len(paths))]:
        if not path.is_file() or not is_under(path.resolve(), Path(dataset['path']).resolve()):
            continue
        try:
            rows, scope = sample_file(path, max(1, (limit - len(records) + 1) // 2), rng.randrange(2**31))
        except (OSError, ValueError, RuntimeError) as exc:
            scopes.append(f'{path.name}: {exc}')
            continue
        records.extend({'file': path.name, 'path': str(path), 'record': row} for row in rows)
        scopes.append(scope)
        if len(records) >= limit:
            break
    rng.shuffle(records)
    return {'records': records[:limit], 'scope': '; '.join(dict.fromkeys(scopes)) or '未发现可读取的样本文件'}


def preview_text(path: Path, max_bytes: int) -> dict:
    size = path.stat().st_size
    with path.open('rb') as handle:
        raw = handle.read(max_bytes)
    return {'path': str(path), 'size': size, 'text': raw.decode('utf-8', errors='replace'), 'truncated': size > max_bytes}


def preview_text_head(path: Path, max_lines: int = 100, max_bytes: int = 1024 * 1024) -> dict:
    """Read the original first lines of a text file, with a byte safety limit."""
    def read_lines(handle) -> dict:
        lines = []
        remaining = max_bytes
        truncated = False
        for _ in range(max_lines):
            line = handle.readline(remaining + 1)
            if not line:
                break
            encoded = line.encode('utf-8', errors='replace')
            if len(encoded) > remaining:
                lines.append(encoded[:remaining].decode('utf-8', errors='ignore'))
                truncated = True
                break
            lines.append(line)
            remaining -= len(encoded)
            if remaining == 0:
                truncated = True
                break
        return {'text': ''.join(lines), 'lines': len(lines), 'truncated': truncated}

    if path.name.lower().endswith('.gz'):
        with gzip.open(path, 'rt', encoding='utf-8', errors='replace') as text:
            return read_lines(text)
    if path.name.lower().endswith(('.zst', '.zsd')):
        try:
            import zstandard
        except ImportError as exc:
            raise RuntimeError('请安装 zstandard 以读取压缩样本') from exc
        with path.open('rb') as raw, zstandard.ZstdDecompressor().stream_reader(raw) as stream:
            with io.TextIOWrapper(stream, encoding='utf-8', errors='replace') as text:
                return read_lines(text)
    with path.open('r', encoding='utf-8', errors='replace') as text:
        return read_lines(text)


def format_text_preview(text: str, filename: str, max_output_chars: int = 1_000_000) -> str:
    lower = filename.lower()
    if lower.endswith(('.jsonl', '.ndjson', '.jsonl.zst', '.jsonl.zsd', '.ndjson.zst', '.ndjson.zsd', '.jsonl.gz', '.ndjson.gz')):
        output = []
        size = 0
        for number, line in enumerate(text.splitlines(), 1):
            if not line.strip():
                continue
            try:
                formatted = json.dumps(json.loads(line), ensure_ascii=False, indent=2)
            except ValueError:
                formatted = f'第 {number} 行不是完整 JSON：{line[:500]}'
            size += len(formatted)
            if size > max_output_chars:
                output.append('… 格式化结果已截断')
                break
            output.append(formatted)
        return '\n\n'.join(output)
    if lower.endswith(('.json', '.json.zst', '.json.zsd', '.json.gz')):
        return json.dumps(json.loads(text), ensure_ascii=False, indent=2)[:max_output_chars]
    raise ValueError('仅支持 JSON、JSONL 和 NDJSON 文本格式化')
