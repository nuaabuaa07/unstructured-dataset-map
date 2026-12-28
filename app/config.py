from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml


PROJECT_DIR = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class InitialEndpointGroup:
    name: str
    model: str
    api_key: str
    endpoints: tuple[str, ...]
    disable_thinking: bool = False
    system_type: str = 'system2'


@dataclass(frozen=True)
class Config:
    project_dir: Path
    database: Path
    artifacts: Path
    host: str
    port: int
    scan_interval_seconds: int
    max_scan_seconds: int
    max_preview_bytes: int
    max_readme_bytes: int
    initial_roots: tuple[str, ...]
    vllm_endpoint: str
    vllm_model: str
    vllm_timeout_seconds: int
    metadata_timeout_seconds: int = 300
    max_llm_concurrency: int = 8
    login_only: bool = False
    initial_endpoint_groups: tuple[InitialEndpointGroup, ...] = ()
    database_mode: str = 'local_snapshot'
    snapshot_interval_seconds: int = 60
    local_database: Path | None = None
    snapshot_database: Path | None = None
    read_replica_enabled: bool = True
    read_replica_interval_seconds: int = 300
    vllm_context_window_tokens: int = 8192
    oversize_prompt_log_limit: int = 0
    management_password: str = ''


def validate_dataset_root(config: Config, root: str | Path) -> None:
    """Keep all platform-owned writes outside the read-only dataset tree."""
    source = Path(root).expanduser().resolve()
    database_dir = config.database.parent.resolve()
    platform_dirs = (
        config.artifacts.resolve(),
        (config.project_dir / 'data').resolve(),  # NiceGUI session secret
        *((config.local_database.parent.resolve(),) if config.local_database else ()),
    )
    contains_database = source == database_dir or source in database_dir.parents
    overlaps_platform_data = any(
        source == target or source in target.parents or target in source.parents
        for target in platform_dirs
    )
    if contains_database or overlaps_platform_data:
        raise ValueError(f'数据根目录不能包含平台存储目录（原始数据集只读）: {source}')


def load_config(path: str | Path) -> Config:
    config_path = Path(path).expanduser().resolve()
    raw: dict[str, Any] = yaml.safe_load(config_path.read_text(encoding='utf-8')) or {}
    if not isinstance(raw, dict):
        raise ValueError('YAML 顶层必须是对象')
    server = raw.get('server') or {}
    storage = raw.get('storage') or {}
    if not isinstance(storage, dict):
        raise ValueError('storage 必须是对象')
    database_mode = str(storage.get('mode', 'local_snapshot')).strip().lower()
    if database_mode not in {'disk', 'memory', 'local_snapshot'}:
        raise ValueError('storage.mode 必须是 disk、memory 或 local_snapshot')
    read_replica = storage.get('read_replica') or {}
    if not isinstance(read_replica, dict) or not isinstance(read_replica.get('enabled', True), bool):
        raise ValueError('storage.read_replica.enabled 必须是 true 或 false')
    scan = raw.get('scan') or {}
    llm = raw.get('vllm') or {}
    if not isinstance(llm, dict):
        raise ValueError('vllm 必须是对象')
    auth = raw.get('auth') or {}
    if not isinstance(auth, dict) or not isinstance(auth.get('login_only', False), bool):
        raise ValueError('auth.login_only 必须是 true 或 false')
    if not isinstance(auth.get('management_password', ''), str):
        raise ValueError('auth.management_password 必须是字符串')
    roots = raw.get('dataset_roots') or []
    if not isinstance(roots, list):
        raise ValueError('dataset_roots 必须是列表')
    presets = llm.get('endpoint_groups') or []
    if not isinstance(presets, list):
        raise ValueError('vllm.endpoint_groups 必须是列表')
    from .llm_groups import parse_endpoints
    initial_endpoint_groups = []
    seen_names = set()
    for index, item in enumerate(presets, 1):
        if not isinstance(item, dict):
            raise ValueError(f'第 {index} 个预制 Endpoint Group 必须是对象')
        name, model = str(item.get('name') or '').strip(), str(item.get('model') or '').strip()
        if not name or len(name) > 80 or not model:
            raise ValueError(f'第 {index} 个预制 Endpoint Group 需要名称（不超过 80 字）和模型名称')
        if name in seen_names:
            raise ValueError(f'预制 Endpoint Group 名称重复：{name}')
        seen_names.add(name)
        endpoints = item.get('endpoints')
        if not isinstance(endpoints, list) or not endpoints or not all(isinstance(url, str) for url in endpoints):
            raise ValueError(f'预制 Endpoint Group {name} 的 endpoints 必须是非空 URL 列表')
        try:
            urls = parse_endpoints(json.dumps(endpoints, ensure_ascii=False))
        except ValueError as exc:
            raise ValueError(f'预制 Endpoint Group {name}：{exc}') from exc
        if not isinstance(item.get('disable_thinking', False), bool):
            raise ValueError(f'预制 Endpoint Group {name} 的 disable_thinking 必须是 true 或 false')
        system_type = item.get('system_type', 'system2')
        if system_type not in {'system1', 'system2'}:
            raise ValueError(f'预制 Endpoint Group {name} 的 system_type 必须是 system1 或 system2')
        api_key = item.get('api_key', '')
        if not isinstance(api_key, str):
            raise ValueError(f'预制 Endpoint Group {name} 的 api_key 必须是字符串')
        initial_endpoint_groups.append(InitialEndpointGroup(
            name, model, api_key, tuple(urls), item.get('disable_thinking', False), system_type))

    def local_path(value: str) -> Path:
        candidate = Path(value).expanduser()
        return (candidate if candidate.is_absolute() else PROJECT_DIR / candidate).resolve()

    local_database = None
    if database_mode == 'local_snapshot':
        local_value = Path(str(storage.get('local_database', '/tmp/dataset_detect_platform/platform.sqlite3'))).expanduser()
        if not local_value.is_absolute():
            raise ValueError('storage.local_database 必须是本地文件系统的绝对路径')
        local_database = local_value.resolve()
        if local_database == PROJECT_DIR or PROJECT_DIR in local_database.parents:
            raise ValueError('storage.local_database 必须位于项目目录之外的本地文件系统')
    snapshot_database = local_path(str(storage.get('snapshot', 'data/platform.sqlite3.snapshot')))

    result = Config(
        project_dir=PROJECT_DIR,
        database=local_path(storage.get('database', 'data/platform.sqlite3')),
        artifacts=local_path(storage.get('artifacts', 'data/users')),
        host=str(server.get('host', '127.0.0.1')),
        port=int(server.get('port', 8790)),
        scan_interval_seconds=max(60, int(scan.get('interval_seconds', 300))),
        max_scan_seconds=max(10, int(scan.get('max_seconds', 28800))),
        max_preview_bytes=max(4096, int(raw.get('max_preview_bytes', 262144))),
        max_readme_bytes=max(4096, int(raw.get('max_readme_bytes', 65536))),
        initial_roots=tuple(str(local_path(str(p))) for p in roots),
        vllm_endpoint=str(llm.get('endpoint', '')).rstrip('/'),
        vllm_model=str(llm.get('model', '')),
        vllm_timeout_seconds=max(5, int(llm.get('timeout_seconds', 90))),
        metadata_timeout_seconds=max(30, int(llm.get('metadata_timeout_seconds', 300))),
        max_llm_concurrency=max(1, int(llm.get('max_concurrency', 8))),
        vllm_context_window_tokens=max(4096, int(llm.get('context_window_tokens', 8192))),
        oversize_prompt_log_limit=max(0, min(2, int(llm.get('oversize_prompt_log_limit', 0)))),
        login_only=auth.get('login_only', False),
        management_password=auth.get('management_password', ''),
        initial_endpoint_groups=tuple(initial_endpoint_groups),
        database_mode=database_mode,
        snapshot_interval_seconds=max(10, int(storage.get('snapshot_interval_seconds', 60))),
        local_database=local_database,
        snapshot_database=snapshot_database,
        read_replica_enabled=read_replica.get('enabled', True),
        read_replica_interval_seconds=max(10, int(read_replica.get('interval_seconds', 300))),
    )
    for target in (result.database, result.artifacts, result.snapshot_database):
        if target != PROJECT_DIR and PROJECT_DIR not in target.parents:
            raise ValueError(f'数据库、快照和产物目录必须位于项目目录内: {target}')
    if result.snapshot_database == result.database:
        raise ValueError('storage.snapshot 不能与 storage.database 相同')
    for root in result.initial_roots:
        validate_dataset_root(result, root)
    result.database.parent.mkdir(parents=True, exist_ok=True)
    result.snapshot_database.parent.mkdir(parents=True, exist_ok=True)
    result.artifacts.mkdir(parents=True, exist_ok=True)
    return result
