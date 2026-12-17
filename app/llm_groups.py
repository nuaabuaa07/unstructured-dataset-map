"""Per-user OpenAI-compatible endpoint groups and round-robin requests."""

from __future__ import annotations

import json
import threading
import time
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import yaml

from .config import Config
from .database import Database
from .diagnostics import logger as diagnostic_logger


MAX_GROUP_PARALLELISM = 8
MAX_ENDPOINTS_PER_GROUP = 5000
DEFAULT_FAILOVER_ATTEMPTS = 5


def safe_endpoint(url: str) -> str:
    """Show which endpoint was used without URL credentials or query tokens."""
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or 'unknown'
        port = f':{parsed.port}' if parsed.port else ''
        return f'{parsed.scheme}://{host}{port}'
    except ValueError:
        return '[无效 Endpoint 地址]'


def group_parallelism(db: Database, user_id: int, group_id: int | None,
                      max_concurrency: int = MAX_GROUP_PARALLELISM,
                      requested: int | None = None) -> int:
    """Bound simultaneous requests by distinct addresses in the selected group."""
    if not group_id:
        return 1
    row = db.one('SELECT endpoints_json FROM endpoint_groups WHERE id=? AND user_id=?',
                 (group_id, user_id))
    if not row:
        raise ValueError('Endpoint Group 不存在')
    available = min(max_concurrency, max(1, len(json.loads(row['endpoints_json']))))
    return min(available, requested) if requested and requested > 0 else available


def parse_endpoints(value: str) -> list[str]:
    value = value.strip()
    if not value:
        return []
    lines = [line.strip() for line in value.splitlines() if line.strip()]
    if all(line.startswith(('http://', 'https://')) for line in lines):
        parsed = lines
    else:
        try:
            parsed = yaml.safe_load(value)
        except yaml.YAMLError as exc:
            raise ValueError('Endpoint 列表格式无效') from exc
    if isinstance(parsed, dict):
        parsed = parsed.get('endpoints')
    if isinstance(parsed, str):
        parsed = [line.strip() for line in value.splitlines() if line.strip()]
    if not isinstance(parsed, list):
        raise ValueError('请粘贴 endpoints: 列表或每行一个 URL')
    urls = []
    for raw in parsed:
        url = str(raw).strip().rstrip('/')
        if not url.startswith(('http://', 'https://')):
            raise ValueError(f'Endpoint 必须以 http:// 或 https:// 开头：{url[:120]}')
        if url not in urls:
            urls.append(url)
    if len(urls) > MAX_ENDPOINTS_PER_GROUP:
        raise ValueError(f'每组最多配置 {MAX_ENDPOINTS_PER_GROUP} 个 Endpoint')
    return urls


def completion_url(url: str) -> str:
    return url if url.endswith('/chat/completions') else url.rstrip('/') + '/chat/completions'


def request_completion(url: str, model: str, api_key: str, messages: list[dict], timeout: int,
                       *, temperature: float = 0, disable_thinking: bool = False,
                       max_tokens: int | None = None,
                       response_format: dict | None = None,
                       debug: Callable[[str, str], None] | None = None,
                       response_info: Callable[[dict], None] | None = None) -> str:
    payload = {'model': model, 'temperature': temperature, 'messages': messages}
    if max_tokens is not None:
        payload['max_tokens'] = max_tokens
    if disable_thinking:
        payload['enable_thinking'] = False
    if response_format is not None:
        payload['response_format'] = response_format
    body = json.dumps(payload,
                      ensure_ascii=False).encode('utf-8')
    headers = {'Content-Type': 'application/json'}
    if api_key:
        headers['Authorization'] = 'Bearer ' + api_key
    request = Request(completion_url(url), data=body, headers=headers, method='POST')
    started = time.monotonic()
    phase = '等待连接与响应头'
    finished = threading.Event()
    endpoint = safe_endpoint(url)
    if debug:
        debug('info', f'HTTP 请求开始：{endpoint} · timeout={timeout}s · 请求体 {len(body)} bytes · '
              f'temperature={temperature} · enable_thinking={"false" if disable_thinking else "未指定"} · '
              f'max_tokens={max_tokens if max_tokens is not None else "未指定"} · '
              f'response_format={response_format.get("type", "未知") if response_format else "未指定"}')

        def watch_request():
            while not finished.wait(15):
                elapsed = time.monotonic() - started
                message = f'HTTP 请求仍在等待：{endpoint} · {phase} · 已等待 {elapsed:.1f}s'
                try:
                    debug('warning', message)
                except Exception:
                    diagnostic_logger.warning('%s', message)

        threading.Thread(target=watch_request, name='llm-request-watch', daemon=True).start()
    try:
        with urlopen(request, timeout=timeout) as response:
            phase = '读取响应体'
            if debug:
                debug('info', f'HTTP 响应头已到达：{endpoint} · {time.monotonic() - started:.1f}s')
            raw_response = response.read()
            content_type = getattr(response, 'headers', None)
            content_type = content_type.get('Content-Type', '') if content_type else ''
            try:
                reply = json.loads(raw_response)
            except (ValueError, TypeError) as exc:
                if response_info:
                    try:
                        response_info({'endpoint': endpoint, 'response_bytes': len(raw_response),
                                       'content_type': content_type[:80],
                                       'elapsed_seconds': round(time.monotonic() - started, 2),
                                       'response_parse_error': type(exc).__name__})
                    except Exception:
                        diagnostic_logger.exception('Endpoint 响应摘要回调失败')
                if debug:
                    debug('error', f'HTTP 响应体不是 JSON：{endpoint} · '
                          f'{len(raw_response)} bytes · Content-Type {content_type or "未提供"} · '
                          f'{type(exc).__name__}: {exc}')
                raise
        if debug:
            debug('info', f'HTTP 响应体读取完成：{endpoint} · {time.monotonic() - started:.1f}s')
        if not isinstance(reply, dict) or not isinstance(reply.get('choices'), list) or not reply['choices']:
            if debug:
                debug('error', f'HTTP 响应结构异常：{endpoint} · 缺少非空 choices 数组 · '
                      f'响应体={len(raw_response)} bytes')
            raise ValueError('响应缺少非空 choices 数组')
        choice = reply['choices'][0]
        if not isinstance(choice, dict) or not isinstance(choice.get('message'), dict):
            if debug:
                debug('error', f'HTTP 响应结构异常：{endpoint} · choices[0].message 不是对象 · '
                      f'响应体={len(raw_response)} bytes')
            raise ValueError('choices[0].message 不是对象')
        message = choice['message']
        content = message.get('content')
        reasoning = message.get('reasoning_content') or message.get('reasoning')
        usage = reply.get('usage') or {}
        if not isinstance(usage, dict):
            usage = {}
        if response_info:
            try:
                response_info({
                    'endpoint': endpoint,
                    'model': model,
                    'request_bytes': len(body),
                    'response_id': str(reply.get('id') or '')[:80],
                    'finish_reason': str(choice.get('finish_reason'))[:40],
                    'content_chars': len(content) if isinstance(content, (str, list)) else 0,
                    'message_content_type': type(content).__name__,
                    'reasoning_chars': len(reasoning) if isinstance(reasoning, str) else 0,
                    'prompt_tokens': usage.get('prompt_tokens'),
                    'completion_tokens': usage.get('completion_tokens'),
                    'response_bytes': len(raw_response),
                    'elapsed_seconds': round(time.monotonic() - started, 2),
                })
            except Exception:
                diagnostic_logger.exception('Endpoint 响应摘要回调失败')
        if debug:
            debug('info', f'模型响应摘要：{endpoint} · '
                  f'finish_reason={str(choice.get("finish_reason"))[:40]} · '
                  f'content类型={type(content).__name__} · '
                  f'content长度={len(content) if isinstance(content, (str, list)) else 0} · '
                  f'reasoning长度={len(reasoning) if isinstance(reasoning, str) else 0} · '
                  f'prompt_tokens={usage.get("prompt_tokens", "未知")} · '
                  f'completion_tokens={usage.get("completion_tokens", "未知")} · '
                  f'total_tokens={usage.get("total_tokens", "未知")} · '
                  f'响应体={len(raw_response)} bytes')
            if choice.get('finish_reason') == 'length':
                debug('warning', f'模型响应因长度限制被截断：{endpoint} · '
                      '后续 JSON 解析可能失败；检查 completion_tokens 和服务端输出上限')
            if content is None or content == '':
                debug('warning', f'模型返回空 content：{endpoint} · '
                      f'reasoning长度={len(reasoning) if isinstance(reasoning, str) else 0}；'
                      '检查推理模式与输出 token 限制')
        return str(content).strip()
    except HTTPError as exc:
        raw = exc.read(2048).decode('utf-8', errors='replace')
        try:
            detail = json.loads(raw)
            if isinstance(detail, dict):
                detail = detail.get('error') or detail.get('detail') or detail.get('message') or ''
                if isinstance(detail, dict):
                    detail = detail.get('message') or detail.get('type') or ''
            detail = str(detail)
        except ValueError:
            detail = raw
        if api_key:
            detail = detail.replace(api_key, '[REDACTED]')
        raise RuntimeError(f'Endpoint HTTP {exc.code}: {detail[:600]}') from exc
    except (URLError, TimeoutError, KeyError, IndexError, TypeError, ValueError) as exc:
        detail = str(exc).replace(api_key, '[REDACTED]') if api_key else str(exc)
        raise RuntimeError(f'Endpoint 请求失败：{type(exc).__name__}: {detail[:600]}') from exc
    finally:
        finished.set()


def group_completion(db: Database, config: Config, user_id: int, group_id: int,
                     messages: list[dict], *, temperature: float = 0,
                     timeout_seconds: int | None = None,
                     max_attempts: int | None = None,
                     max_tokens: int | None = None,
                     response_format: dict | None = None,
                     trace: Callable[[str, str], None] | None = None,
                     response_info: Callable[[dict], None] | None = None,
                     cancelled: Callable[[], bool] | None = None) -> tuple[str, str]:
    if cancelled and cancelled():
        raise InterruptedError('操作已终止')
    with db.connect() as conn:
        # Keep the round-robin cursor unique when several workers start together.
        conn.execute('BEGIN IMMEDIATE')
        group = conn.execute('SELECT * FROM endpoint_groups WHERE id=? AND user_id=?',
                             (group_id, user_id)).fetchone()
        if not group:
            raise ValueError('Endpoint Group 不存在')
        endpoints = json.loads(group['endpoints_json'])
        if not endpoints or not group['model']:
            raise ValueError('Endpoint Group 需要模型名称和至少一个地址')
        start = group['next_index'] % len(endpoints)
        conn.execute('UPDATE endpoint_groups SET next_index=? WHERE id=?', (start + 1, group_id))
        model, api_key = group['model'], group['api_key']
    errors = []
    attempt_limit = min(len(endpoints), max_attempts if max_attempts is not None
                        else DEFAULT_FAILOVER_ATTEMPTS)
    for offset in range(attempt_limit):
        if cancelled and cancelled():
            raise InterruptedError('操作已终止')
        url = endpoints[(start + offset) % len(endpoints)]
        endpoint = safe_endpoint(url)
        if trace:
            trace('info', f'调用 Endpoint {offset + 1}/{attempt_limit}：{endpoint} · 模型 {model}')
        started = time.monotonic()
        try:
            content = request_completion(url, model, api_key, messages,
                                         timeout_seconds or config.vllm_timeout_seconds,
                                         temperature=temperature,
                                         disable_thinking=bool(group['disable_thinking']),
                                         max_tokens=max_tokens,
                                         response_format=response_format,
                                         debug=trace,
                                         response_info=response_info)
            if cancelled and cancelled():
                raise InterruptedError('操作已终止')
            if trace:
                trace('info', f'Endpoint 返回成功：{endpoint} · {time.monotonic() - started:.1f}s · '
                      f'{len(content)} 字符')
            return content, model
        except RuntimeError as exc:
            if cancelled and cancelled():
                raise InterruptedError('操作已终止') from exc
            if trace:
                trace('error', f'Endpoint 调用失败：{endpoint} · {time.monotonic() - started:.1f}s · {exc}')
            errors.append(f'{endpoint}: {exc}')
    raise RuntimeError('组内所有 Endpoint 请求失败：' + '；'.join(errors[:5]))
