from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from fastapi import HTTPException

from app.pdf_preview import pdf_preview_response
from app.scanner import is_under


class _Service:
    def __init__(self, root: Path):
        self.root = root.resolve()

    def resolve_user_path(self, user_id: int, raw_path: str) -> Path:
        path = Path(raw_path).resolve()
        if user_id != 1 or not is_under(path, self.root):
            raise PermissionError('outside root')
        return path


class PdfPreviewTests(unittest.TestCase):
    def test_valid_pdf_is_inline_and_private(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'example.pdf'
            path.write_bytes(b'%PDF-1.7\n%%EOF\n')

            response = pdf_preview_response(_Service(Path(directory)), 1, str(path))

            self.assertEqual(response.media_type, 'application/pdf')
            self.assertIn('inline', response.headers['content-disposition'])
            self.assertEqual(response.headers['cache-control'], 'private, no-store')
            self.assertEqual(response.headers['x-frame-options'], 'SAMEORIGIN')

    def test_outside_root_and_invalid_content_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as outside:
            root = Path(directory)
            invalid = root / 'invalid.pdf'
            invalid.write_text('not a PDF', encoding='utf-8')
            valid = Path(outside) / 'secret.pdf'
            valid.write_bytes(b'%PDF-1.7\n')
            service = _Service(root)

            for path, status in ((valid, 403), (invalid, 415), (root / 'missing.pdf', 404)):
                with self.subTest(path=path), self.assertRaises(HTTPException) as caught:
                    pdf_preview_response(service, 1, str(path))
                self.assertEqual(caught.exception.status_code, status)


if __name__ == '__main__':
    unittest.main()
