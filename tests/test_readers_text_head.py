from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.readers import preview_text_head


class TextHeadTests(unittest.TestCase):
    def test_preserves_original_first_100_lines(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'sample.txt'
            lines = ['  first line  \n', '\n'] + [f'第 {number} 行\n' for number in range(2, 110)]
            path.write_text(''.join(lines), encoding='utf-8')

            result = preview_text_head(path)

            self.assertEqual(result['text'], ''.join(lines[:100]))
            self.assertEqual(result['lines'], 100)
            self.assertFalse(result['truncated'])

    def test_large_line_is_bounded_without_json_wrapping(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'large.txt'
            path.write_text('a' * 40 + '\nnext line\n', encoding='utf-8')

            result = preview_text_head(path, max_bytes=16)

            self.assertEqual(result['text'], 'a' * 16)
            self.assertEqual(result['lines'], 1)
            self.assertTrue(result['truncated'])


if __name__ == '__main__':
    unittest.main()
