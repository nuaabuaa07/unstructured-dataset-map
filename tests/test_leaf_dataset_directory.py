from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.scanner import validate_leaf_dataset_directory


class LeafDatasetDirectoryTests(unittest.TestCase):
    def test_accepts_directory_containing_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / 'data.jsonl').write_text('{}\n', encoding='utf-8')
            self.assertEqual(validate_leaf_dataset_directory(directory), directory.resolve())

    def test_rejects_child_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / 'nested').mkdir()
            with self.assertRaisesRegex(ValueError, '只允许叶子目录'):
                validate_leaf_dataset_directory(directory)

    def test_rejects_symlink_to_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            child = directory / 'nested'
            child.mkdir()
            leaf = directory / 'leaf'
            leaf.mkdir()
            (leaf / 'linked').symlink_to(child, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, '只允许叶子目录'):
                validate_leaf_dataset_directory(leaf)

    def test_rejects_file_path(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'data.jsonl'
            path.write_text('{}\n', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, '不是目录'):
                validate_leaf_dataset_directory(path)
