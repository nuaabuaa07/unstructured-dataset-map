"""One physical catalog with permission-scoped compatibility views.

The legacy service API uses ``user_id`` when reading catalog tables.  These
views expose a shared row once to each account whose granted root contains its
path.  The underlying rows, metadata, and recognition results remain single
copies.  User-owned jobs and endpoint groups stay in their original tables.
"""

from __future__ import annotations

import sqlite3

from .diagnostics import logger as diagnostic_logger


SHARED_TABLES = (
    'datasets', 'metadata_snapshots', 'metadata_runs',
    'quality_results', 'content_results', 'content_dimensions',
)


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row['name'] for row in conn.execute(f'PRAGMA table_info({table})')]


def _view_columns(conn: sqlite3.Connection, table: str, *, owner: str,
                  replacements: dict[str, str]) -> str:
    return ','.join(f'{replacements[column]} AS "{column}"' if column in replacements
                    else f'{owner}."{column}"'
                    for column in _columns(conn, f'catalog_{table}'))


def _create_dataset_view(conn: sqlite3.Connection) -> None:
    root_id = '''COALESCE((SELECT r.id FROM roots r
        WHERE r.user_id=access.user_id AND
          (d.path=r.path OR substr(d.path,1,length(r.path)+1)=r.path||'/')
        ORDER BY length(r.path) DESC,r.id DESC LIMIT 1),d.root_id)'''
    columns = _view_columns(conn, 'datasets', owner='d', replacements={
        'user_id': 'access.user_id', 'root_id': root_id,
    })
    conn.execute(f'''CREATE VIEW datasets AS SELECT {columns}
        FROM catalog_datasets d
        JOIN (SELECT DISTINCT user_id FROM user_root_permissions) access
          ON EXISTS (SELECT 1 FROM user_root_permissions p
            WHERE p.user_id=access.user_id AND
              (d.path=p.path OR substr(d.path,1,length(p.path)+1)=p.path||'/'))''')
    update_columns = [column for column in _columns(conn, 'catalog_datasets')
                      if column not in ('id', 'user_id', 'root_id')]
    assignments = ','.join(f'"{column}"=NEW."{column}"' for column in update_columns)
    conn.execute(f'''CREATE TRIGGER datasets_update INSTEAD OF UPDATE ON datasets
        BEGIN UPDATE catalog_datasets SET {assignments} WHERE id=OLD.id; END''')
    conn.execute('''CREATE TRIGGER datasets_delete INSTEAD OF DELETE ON datasets
        BEGIN DELETE FROM catalog_datasets WHERE id=OLD.id; END''')


def _create_result_view(conn: sqlite3.Connection, table: str, parent: str,
                        parent_key: str) -> None:
    columns = _view_columns(conn, table, owner='result',
                            replacements={'user_id': 'visible.user_id'})
    conn.execute(f'''CREATE VIEW {table} AS SELECT {columns}
        FROM catalog_{table} result JOIN {parent} visible
          ON visible.id=result.{parent_key}''')


def migrate_shared_catalog(conn: sqlite3.Connection) -> None:
    """Discard obsolete per-account catalog data, retaining users/settings/roots.

    Caller has already run all legacy column migrations.  SQLite table renames
    update the foreign-key references to point at the physical catalog tables.
    """
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='catalog_datasets'").fetchone():
        return
    old_count = conn.execute('SELECT COUNT(*) AS n FROM datasets').fetchone()['n']
    if old_count:
        diagnostic_logger.warning('共享目录迁移开始：清空旧账号数据集及识别结果 old_dataset_rows=%s',
                                  old_count)
    # These records refer to old per-account dataset IDs and cannot be reused.
    # Group and favorite cleanup was explicitly accepted for this migration.
    for table in ('group_items', 'groups', 'favorites',
                  'metadata_job_logs', 'metadata_reports', 'metadata_jobs',
                  'metadata_batches', 'quality_batches', 'quality_jobs',
                  'content_dimensions', 'content_results', 'content_jobs',
                  'quality_results', 'metadata_runs', 'metadata_snapshots',
                  'scan_checkpoints', 'scan_reports', 'scan_rejections',
                  'datasets'):
        conn.execute(f'DELETE FROM {table}')
    # Old automated jobs must not start writing into the new shared catalog.
    conn.execute('UPDATE automation_settings SET enabled=0,last_run_at=NULL,last_error=NULL')
    for table in SHARED_TABLES:
        conn.execute(f'ALTER TABLE {table} RENAME TO catalog_{table}')
    conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_catalog_datasets_path '
                 'ON catalog_datasets(path)')
    conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_catalog_quality_identity '
                 'ON catalog_quality_results(dataset_id,recognizer,endpoint_group_id,model_name)')
    _create_dataset_view(conn)
    for table in ('metadata_snapshots', 'metadata_runs', 'quality_results', 'content_results'):
        _create_result_view(conn, table, 'datasets', 'dataset_id')
    _create_result_view(conn, 'content_dimensions', 'content_results', 'result_id')
    if old_count:
        diagnostic_logger.warning('共享目录迁移完成：请由管理员重新扫描并生成元数据、质量与内容结果')
