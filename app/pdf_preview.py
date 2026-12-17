"""Authenticated, range-friendly responses for raw PDF previews."""

from __future__ import annotations

from fastapi import HTTPException
from starlette.responses import FileResponse

from .services import PlatformService


def pdf_preview_response(service: PlatformService, user_id: int, raw_path: str) -> FileResponse:
    try:
        path = service.resolve_user_path(user_id, raw_path)
    except (PermissionError, ValueError, OSError) as exc:
        raise HTTPException(status_code=403, detail='无权访问此文件') from exc
    if path.suffix.lower() != '.pdf':
        raise HTTPException(status_code=415, detail='仅支持 PDF 预览')
    try:
        if not path.is_file():
            raise HTTPException(status_code=404, detail='文件不存在')
        with path.open('rb') as handle:
            if handle.read(5) != b'%PDF-':
                raise HTTPException(status_code=415, detail='文件不是有效的 PDF')
    except OSError as exc:
        raise HTTPException(status_code=404, detail='文件无法读取') from exc
    return FileResponse(
        path, media_type='application/pdf', filename=path.name,
        content_disposition_type='inline',
        headers={
            'Cache-Control': 'private, no-store',
            'X-Content-Type-Options': 'nosniff',
            'X-Frame-Options': 'SAMEORIGIN',
        },
    )
