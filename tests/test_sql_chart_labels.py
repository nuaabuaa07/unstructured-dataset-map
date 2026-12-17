from __future__ import annotations

import unittest

from app.quality_recognition import propella_chart_value_labels
from app.ui_sql_exploration import _chart_columns, _decile_curve


class SqlChartLabelsTests(unittest.TestCase):
    def test_decile_chart_uses_bucket_as_category_and_count_as_measure(self):
        rows = [{'decile': index, 'n': 43644,
                 'low': (index - 1) / 10, 'high': index / 10}
                for index in range(1, 11)]
        self.assertEqual(_chart_columns(['decile', 'n', 'low', 'high'], rows),
                         ('decile', 'n'))
        self.assertEqual(_chart_columns(['category', 'count'],
                                        [{'category': 'zh', 'count': 30}]),
                         ('category', 'count'))

    def test_decile_curve_uses_score_boundaries_and_cumulative_counts(self):
        rows = [{'decile': index, 'n': 43644,
                 'low': 0.07 if index == 1 else index / 10,
                 'high': 0.95 + index / 200}
                for index in range(1, 11)]
        curve = _decile_curve(['decile', 'n', 'low', 'high'], rows)
        self.assertEqual([point['value'][0] for point in curve],
                         list(range(0, 101, 10)))
        self.assertEqual(curve[0]['value'][1], 0.07)
        self.assertEqual(curve[1]['value'][1], rows[0]['high'])
        self.assertEqual(curve[-1]['value'][1], rows[-1]['high'])
        self.assertEqual(curve[1]['count'], 43644)

        uneven = [dict(rows[0], n=1), dict(rows[1], n=3)]
        self.assertEqual([point['value'][0] for point in
                          _decile_curve(['decile', 'n', 'low', 'high'], uneven)],
                         [0, 25.0, 100.0])
        self.assertIsNone(_decile_curve(['category', 'n'],
                                        [{'category': 'zh', 'n': 4}]))

    def test_known_dimension_uses_quality_recognition_translation(self):
        self.assertEqual(propella_chart_value_labels('content_quality', ['good', 'poor']),
                         [('良好', 'good'), ('较差', 'poor')])
        self.assertEqual(propella_chart_value_labels('commercial_bias', ['moderate']),
                         [('中等', 'moderate')])

    def test_alias_infers_only_unambiguous_dimension(self):
        self.assertEqual(propella_chart_value_labels('category', ['good', 'poor']),
                         [('良好', 'good'), ('较差', 'poor')])
        self.assertEqual(propella_chart_value_labels('category', ['moderate']),
                         [('moderate', 'moderate')])
        self.assertEqual(propella_chart_value_labels('category', ['unknown']),
                         [('unknown', 'unknown')])


if __name__ == '__main__':
    unittest.main()
