from __future__ import annotations

import unittest
from urllib.parse import parse_qs, urlsplit

from app.dataset_filters import dataset_hit, facet_explorer_url


class DashboardFacetLinkTests(unittest.TestCase):
    def test_link_encodes_dimension_and_chinese_tag(self):
        url = facet_explorer_url('topic', '人工智能 / 数据')
        parsed = urlsplit(url)
        self.assertEqual(parsed.path, '/directory')
        self.assertEqual(parse_qs(parsed.query), {
            'view': ['dataset'],
            'dimension': ['topic'],
            'tag': ['人工智能 / 数据'],
        })

    def test_target_filter_matches_only_selected_dimension_value(self):
        item = {'name': '示例', 'path': '/datasets/example', 'level': 1,
                'tags_json': '{"topic":["人工智能","网络安全"],"domain":["科技"]}'}
        self.assertTrue(dataset_hit(item, '', 4, {'topic': {'人工智能'}}))
        self.assertFalse(dataset_hit(item, '', 4, {'topic': {'市场调研'}}))
        self.assertFalse(dataset_hit(item, '', 4, {'domain': {'医疗'}}))


if __name__ == '__main__':
    unittest.main()
