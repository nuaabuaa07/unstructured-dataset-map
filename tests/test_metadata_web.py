"""Public-search privacy and failure-mode checks for metadata generation."""

import sys
import types
import unittest
from unittest.mock import patch

from app.metadata_web import search_public_sources


class MetadataWebTests(unittest.TestCase):
    def test_search_uses_only_public_reference_in_current_readme(self):
        queries = []

        class FakeDDGS:
            def __init__(self, timeout):
                self.assert_timeout = timeout

            def text(self, query, max_results):
                queries.append(query)
                return [
                    {'title': 'Dataset card', 'href': 'https://huggingface.co/datasets/org/data',
                     'body': 'Public card'},
                    {'title': 'Unrelated', 'href': 'https://example.com/other', 'body': 'Ignore'},
                ]

        parts = [
            {'dataset_path': '/private/parent', 'text': 'https://github.com/secret/internal'},
            {'dataset_path': '/private/current',
             'text': 'Local sample: very-private-text. Public: https://huggingface.co/datasets/org/data'},
        ]
        with patch.dict(sys.modules, {'ddgs': types.SimpleNamespace(DDGS=FakeDDGS)}):
            sources = search_public_sources(parts, '/private/current')
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0]['url'], 'https://huggingface.co/datasets/org/data')
        self.assertEqual(len(queries), 1)
        self.assertNotIn('/private', queries[0])
        self.assertNotIn('very-private-text', queries[0])

    def test_no_public_reference_makes_no_search(self):
        with patch.dict(sys.modules, {'ddgs': None}):
            self.assertEqual(search_public_sources(
                [{'dataset_path': '/private/current', 'text': 'https://internal.example/data'}],
                '/private/current', 'internal-customer-corpus'), [])

    def test_short_or_missing_readme_searches_recognized_public_family_only(self):
        queries = []

        class FakeDDGS:
            def __init__(self, timeout):
                self.assert_timeout = timeout

            def text(self, query, max_results):
                queries.append(query)
                return [{'title': 'FineWeb-Edu card',
                         'href': 'https://huggingface.co/datasets/HuggingFaceFW/fineweb-edu',
                         'body': 'Public dataset card'},
                        {'title': 'Unsafe', 'href': 'http://localhost/private', 'body': 'Ignore'}]

        with patch.dict(sys.modules, {'ddgs': types.SimpleNamespace(DDGS=FakeDDGS)}):
            found = search_public_sources([], '/private/fineweb-edu/part01',
                                          'fineweb-edu (ppl_qwen25) part01')
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]['identity_status'], '名称相似，待核实')
        self.assertIn('FineWeb-Edu', queries[0])
        self.assertNotIn('/private', queries[0])
        self.assertNotIn('ppl_qwen25', queries[0])

    def test_long_readme_without_link_does_not_send_name(self):
        with patch.dict(sys.modules, {'ddgs': None}):
            self.assertEqual(search_public_sources(
                [{'dataset_path': '/data/current', 'text': 'A' * 500}],
                '/data/current', 'FineWeb-Edu'), [])

    def test_public_family_in_relative_hint_does_not_send_full_hint(self):
        queries = []

        class FakeDDGS:
            def __init__(self, timeout):
                pass

            def text(self, query, max_results):
                queries.append(query)
                return []

        with patch.dict(sys.modules, {'ddgs': types.SimpleNamespace(DDGS=FakeDDGS)}):
            search_public_sources([], '/private/secret/fineweb-edu/part01', 'part01',
                                  'secret/fineweb-edu/part01')
        self.assertIn('FineWeb-Edu', queries[0])
        self.assertNotIn('secret', queries[0])

    def test_search_failure_keeps_local_generation_available(self):
        class FailingDDGS:
            def __init__(self, timeout):
                raise OSError('offline')

        with patch.dict(sys.modules, {'ddgs': types.SimpleNamespace(DDGS=FailingDDGS)}):
            self.assertEqual(search_public_sources(
                [{'dataset_path': '/data', 'text': 'https://arxiv.org/abs/1234.56789'}], '/data'), [])


if __name__ == '__main__':
    unittest.main()
