from __future__ import annotations

import unittest

from app.metadata import _markdown_description


class MetadataMarkdownTests(unittest.TestCase):
    def test_preserves_markdown_headings(self):
        content = '## 数据概况\n\n观察到 JSONL 样本。'
        self.assertEqual(_markdown_description(content), content)

    def test_converts_plain_sections(self):
        self.assertEqual(_markdown_description('数据概况：\n样本有限。\n优化建议\n人工复核。'),
                         '## 数据概况\n样本有限。\n## 优化建议\n人工复核。')

    def test_plain_paragraph_gets_heading(self):
        self.assertEqual(_markdown_description('仅观察到目录名。'),
                         '## 数据概况\n\n仅观察到目录名。')


if __name__ == '__main__':
    unittest.main()
