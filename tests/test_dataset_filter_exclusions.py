from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from app.dataset_filters import (dataset_hit, facet_counts, facet_dimension_counts,
                                 prepare_dataset_filters)


class DatasetFilterExclusionsTests(unittest.TestCase):
    def setUp(self):
        self.item = {
            'name': '示例', 'path': '/datasets/example', 'level': 3,
            'tags_json': '{"task_type":["问答","分类"],"language":["中文"],"domain":["教育"]}',
        }

    def test_or_within_dimension_and_across_dimensions(self):
        self.assertTrue(dataset_hit(self.item, '', 4, {
            'task_type': {'问答', '翻译'}, 'language': {'中文'},
        }))
        self.assertFalse(dataset_hit(self.item, '', 4, {
            'task_type': {'翻译', '摘要'}, 'language': {'中文'},
        }))
        self.assertFalse(dataset_hit(self.item, '', 4, {
            'task_type': {'问答'}, 'language': {'英文'},
        }))

    def test_any_excluded_enum_vetoes_match(self):
        included = {'task_type': {'问答', '翻译'}, 'language': {'中文'}}
        self.assertFalse(dataset_hit(self.item, '', 4, included, {'task_type': {'分类'}}))
        self.assertFalse(dataset_hit(self.item, '', 4, included, {'domain': {'教育', '医疗'}}))
        self.assertFalse(dataset_hit(self.item, '', 4, included, {'task_type': {'问答'}}))
        self.assertTrue(dataset_hit(self.item, '', 4, included, {'task_type': {'翻译'}, 'domain': {'医疗'}}))
        self.assertFalse(dataset_hit(self.item, '', 4, {}, {'language': {'中文'}}))
        self.assertTrue(dataset_hit(self.item, '', 4, {}, {'language': {'英文'}}))

    def test_level_and_search_still_apply(self):
        self.assertFalse(dataset_hit(self.item, '', 2, {}, {'language': {'英文'}}))
        self.assertFalse(dataset_hit(self.item, 'other', 4, {}, {'language': {'英文'}}))

    def test_prepared_tags_are_shared_by_filters_and_facets(self):
        with patch('app.dataset_filters.json.loads', wraps=json.loads) as parse:
            prepare_dataset_filters([self.item])
            self.assertEqual(parse.call_count, 1)
            self.assertTrue(dataset_hit(self.item, '示例', 4, {'language': {'中文'}}))
            self.assertEqual(facet_counts([self.item], '', 4)[0], 1)
            self.assertEqual(facet_dimension_counts([self.item], '', 4)['language'], 1)
            self.assertEqual(parse.call_count, 1)


if __name__ == '__main__':
    unittest.main()
