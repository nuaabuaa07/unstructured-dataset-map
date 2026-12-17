from __future__ import annotations

import json
import unittest

from app.ui_explorer import dataset_tag_badges


class ExplorerTagBadgesTests(unittest.TestCase):
    def test_each_assigned_enum_uses_its_own_confidence(self):
        dataset = {
            'tags_json': json.dumps({'task_type': ['问答', '分类'], 'language': ['中文']}),
            'metadata_details_json': json.dumps({'tag_details': {
                'task_type': [
                    {'value': '分类', 'confidence': 0.65},
                    {'value': '问答', 'confidence': 0.92},
                ],
            }}),
        }
        dimensions = {'task_type': {'label': '任务类型'}, 'language': {'label': '语言'}}

        self.assertEqual(dataset_tag_badges(dataset, dimensions), [
            ('任务类型', '问答', 0.92),
            ('任务类型', '分类', 0.65),
            ('语言', '中文', None),
        ])

    def test_missing_or_invalid_details_do_not_hide_tags(self):
        dataset = {'tags_json': '{"topic":["科技"]}', 'metadata_details_json': '{invalid'}
        self.assertEqual(dataset_tag_badges(dataset, {}), [('topic', '科技', None)])


if __name__ == '__main__':
    unittest.main()
