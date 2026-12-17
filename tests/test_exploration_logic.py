from __future__ import annotations

import unittest

from app.exploration_logic import (candidate_assessment, distinct_selected_bytes,
                                   infer_intent, keyword_match_rank, matched_dimension_count, matches_filters,
                                   unmet_conditions)


class ExplorationLogicTests(unittest.TestCase):
    def test_intent_uses_explicit_catalog_values(self):
        dimensions = {
            'training_stage': {'values': ['预训练', '持续预训练', '监督微调']},
            'domain': {'values': ['法律', '医疗']},
            'language': {'values': ['中文', '英文']},
            'task_type': {'values': ['问答']},
        }
        self.assertEqual(infer_intent('找中文法律问答 SFT 数据', dimensions), {
            'language': {'中文'}, 'domain': {'法律'}, 'task_type': {'问答'},
            'training_stage': {'监督微调'},
        })
        self.assertEqual(infer_intent('持续预训练', dimensions)['training_stage'], {'持续预训练'})

    def test_filter_and_risks_preserve_unknown_state(self):
        item = {'name': '法律问答', 'path': '/data/legal', 'description': '用于训练',
                'tags_json': '{"domain":["法律"],"language":["中文"]}',
                'readme_path': None, 'sample_paths': '[]', 'metadata_updated_at': None}
        self.assertTrue(matches_filters(item, {'domain': {'法律'}}, '法律'))
        self.assertFalse(matches_filters(item, {'domain': {'医疗'}}))
        self.assertTrue(matches_filters(item, {'domain': {'医疗', '法律'}}))
        self.assertTrue(matches_filters(item, {'domain': {'医疗'}, 'language': {'中文'}}))
        self.assertTrue(matches_filters(item, {'domain': {'医疗'}}, '法律'))
        self.assertFalse(matches_filters(item, {'domain': {'医疗'}, 'language': {'英文'}}, '金融'))
        self.assertTrue(matches_filters(item, {'domain': set()}))
        self.assertEqual(matched_dimension_count(item, {'domain': {'法律'}, 'training_stage': {'监督微调'}}), 1)
        self.assertEqual(unmet_conditions(item, {'training_stage': {'监督微调'}}), ['训练阶段未标注'])
        reasons, risks = candidate_assessment(item, {'domain': {'法律'}})
        self.assertIn('领域匹配：法律', reasons)
        self.assertIn('许可证待确认', risks)

    def test_selected_bytes_excludes_child_under_selected_parent(self):
        total, nested = distinct_selected_bytes([
            {'path': '/data/corpus', 'total_bytes': 100},
            {'path': '/data/corpus/split', 'total_bytes': 40},
            {'path': '/data/other', 'total_bytes': 20},
        ])
        self.assertEqual(total, 120)
        self.assertTrue(nested)

    def test_keyword_rank_prefers_path_over_metadata(self):
        query = 'fineweb'
        path_hit = {'name': '数据', 'path': '/data/fineweb/train'}
        name_hit = {'name': 'FineWeb 数据', 'path': '/data/other'}
        description_hit = {'name': '数据', 'path': '/data/other', 'description': 'FineWeb'}
        self.assertGreater(keyword_match_rank(path_hit, query), keyword_match_rank(name_hit, query))
        self.assertGreater(keyword_match_rank(name_hit, query), keyword_match_rank(description_hit, query))
        self.assertEqual(keyword_match_rank(description_hit, 'unrelated'), 0)


if __name__ == '__main__':
    unittest.main()
