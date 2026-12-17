from __future__ import annotations

import unittest

from app.dataset_filters import auto_expansion_paths, dataset_hit, tree_children


class TreeAutoExpansionTests(unittest.TestCase):
    def setUp(self):
        self.items = [
            {'id': 1, 'parent_id': None, 'root_id': 10, 'level': 1, 'name': 'a', 'path': '/a'},
            {'id': 2, 'parent_id': 1, 'root_id': 10, 'level': 2, 'name': 'b', 'path': '/a/b'},
            {'id': 3, 'parent_id': 2, 'root_id': 10, 'level': 3, 'name': 'c', 'path': '/a/b/c'},
            {'id': 4, 'parent_id': 3, 'root_id': 10, 'level': 4, 'name': 'd', 'path': '/a/b/c/d'},
        ]

    def test_selected_level_expands_its_ancestors(self):
        for level, expected_visible, expected_open in (
            (1, {1}, set()),
            (2, {1, 2}, {1}),
            (3, {1, 2, 3}, {1, 2}),
            (4, {1, 2, 3, 4}, {1, 2, 3}),
        ):
            with self.subTest(level=level):
                predicate = lambda item: dataset_hit(item, '', level, {})
                count, visible, opened, roots = auto_expansion_paths(self.items, level, predicate)
                self.assertEqual(count, 1)
                self.assertEqual(visible, expected_visible)
                self.assertEqual(opened, expected_open)
                self.assertEqual(roots, {10})

    def test_limit_caps_auto_open_but_preserves_match_count(self):
        items = self.items[:2] + [
            {'id': 5, 'parent_id': 1, 'root_id': 10, 'level': 2, 'name': 'e', 'path': '/a/e'},
        ]
        count, visible, opened, roots = auto_expansion_paths(
            items, 2, lambda item: dataset_hit(item, '', 2, {}), limit=1)
        self.assertEqual(count, 2)
        self.assertEqual(visible, {1, 2})
        self.assertEqual(opened, {1})
        self.assertEqual(roots, {10})

    def test_l4_search_opens_matching_branch_without_l4_descendant(self):
        items = [
            {'id': 1, 'parent_id': None, 'root_id': 10, 'level': 1,
             'name': 'cc_news', 'path': '/cc_news'},
            {'id': 2, 'parent_id': 1, 'root_id': 10, 'level': 2,
             'name': 'cc_new_child', 'path': '/cc_news/cc_new_child'},
            {'id': 3, 'parent_id': 2, 'root_id': 10, 'level': 3,
             'name': 'segment', 'path': '/cc_news/cc_new_child/segment'},
        ]
        count, visible, opened, roots = auto_expansion_paths(
            items, 4, lambda item: dataset_hit(item, 'cc_new', 4, {}), limit=1)
        self.assertEqual(count, 0)
        self.assertEqual(visible, {1, 2, 3})
        self.assertEqual(opened, {1, 2})
        self.assertEqual(roots, {10})

    def test_manual_expansion_includes_children_hidden_by_filters(self):
        by_parent = {1: [
            {'id': 2, 'root_id': 10, 'name': 'recent'},
            {'id': 3, 'root_id': 10, 'name': 'older'},
        ]}
        match = lambda item: item['name'] == 'recent'
        self.assertEqual([item['id'] for item in tree_children(by_parent, 1, 10, match)], [2])
        self.assertEqual([item['id'] for item in tree_children(
            by_parent, 1, 10, match, unrestricted=True)], [2, 3])


if __name__ == '__main__':
    unittest.main()
