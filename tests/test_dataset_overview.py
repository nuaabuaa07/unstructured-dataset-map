from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from app.dashboard_charts import CHART_TYPES, dashboard_chart_options
from app.dataset_overview import TAG_CONFIDENCE_THRESHOLD, jsonl_equivalent_bytes, tag_distribution
from app.scanner import discover


class DatasetOverviewTests(unittest.TestCase):
    def test_dashboard_charts_use_pie_donut_and_vertical_count_bars(self):
        values = [{'name': '科技', 'count': 2, 'count_share': 1.0,
                   'size': 2048, 'size_share': 0.8},
                  {'name': '教育', 'count': 1, 'count_share': 0.5,
                   'size': 512, 'size_share': 0.2}]
        self.assertEqual(set(CHART_TYPES.values()), {'pie', 'donut', 'bar'})
        for dimension, kind in CHART_TYPES.items():
            options = dashboard_chart_options(dimension, values, 'count')
            series = options['series'][0]
            if kind == 'bar':
                self.assertEqual(series['type'], 'bar')
                self.assertEqual(options['yAxis']['name'], '加权个数')
                self.assertEqual([item['value'] for item in series['data']], [2, 1])
                self.assertEqual(series['data'][0]['label']['formatter'], '100.0%')
            else:
                self.assertEqual(series['type'], 'pie')
                self.assertEqual([item['value'] for item in series['data']], [2, 1])
                self.assertIn('100.0%  科技', series['data'][0]['name'])
                self.assertNotIn('yAxis', options)

    def test_size_mode_uses_size_values_and_coverage_labels(self):
        values = [{'name': '科技', 'count': 2, 'count_share': 1.0,
                   'size': 2048, 'size_share': 0.8}]
        bar = dashboard_chart_options('topic', values, 'size')
        self.assertEqual(bar['yAxis']['name'], '大小 (KiB)')
        self.assertEqual(bar['series'][0]['data'][0]['value'], 2)
        self.assertEqual(bar['series'][0]['data'][0]['label']['formatter'], '80.0%')
        pie = dashboard_chart_options('language', values, 'size')
        self.assertEqual(pie['series'][0]['data'][0]['value'], 2048)
        self.assertEqual(pie['series'][0]['data'][0]['name'], '80.0%  科技')

    def test_scan_collects_bytes_separately_for_each_format(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            data = root / 'dataset'
            data.mkdir()
            (data / 'a.jsonl').write_bytes(b'a' * 10)
            (data / 'b.parquet').write_bytes(b'b' * 20)
            tree, _ = discover(root, [], time.monotonic() + 10)
        self.assertEqual(tree.format_bytes, {'jsonl': 10, 'parquet': 20})

    def test_jsonl_equivalent_uses_per_format_scan_bytes(self):
        dataset = {
            'format_bytes_json': json.dumps({'jsonl': 100, 'parquet': 50, 'jsonl.zst': 20}),
            'total_bytes': 9999,
            'formats': '[]',
        }
        self.assertEqual(jsonl_equivalent_bytes(dataset), 370)

    def test_legacy_dataset_uses_documented_average_factor(self):
        dataset = {'format_bytes_json': '{}', 'total_bytes': 100,
                   'formats': json.dumps(['jsonl', 'parquet'])}
        self.assertEqual(jsonl_equivalent_bytes(dataset), 250)

    def test_tag_distribution_reports_count_and_size_coverage(self):
        datasets = [
            {'format_bytes_json': json.dumps({'jsonl': 100}), 'total_bytes': 100,
             'formats': '["jsonl"]', 'tags_json': json.dumps({'domain': ['教育', '科技']}),
             'metadata_details_json': json.dumps({'tag_details': {'domain': [
                 {'value': '教育', 'confidence': 0.9}, {'value': '科技', 'confidence': 0.6}]}})},
            {'format_bytes_json': json.dumps({'parquet': 100}), 'total_bytes': 100,
             'formats': '["parquet"]', 'tags_json': json.dumps({'domain': ['科技']}),
             'metadata_details_json': json.dumps({'tag_details': {'domain': [
                 {'value': '科技', 'confidence': 0.9}]}})},
        ]
        values = {item['name']: item for item in tag_distribution(datasets, 'domain')}
        self.assertAlmostEqual(values['科技']['count'], 1.4)
        self.assertEqual(values['科技']['count_share'], 0.7)
        self.assertAlmostEqual(values['科技']['size'], 440)
        self.assertEqual(values['科技']['size_share'], 0.88)
        self.assertAlmostEqual(values['教育']['count'], 0.6)
        self.assertEqual(values['教育']['count_share'], 0.3)
        self.assertEqual(values['教育']['size_share'], 0.12)

    def test_file_format_uses_scanned_formats(self):
        dataset = {'format_bytes_json': json.dumps({'parquet': 100, 'jsonl': 100}),
                   'total_bytes': 200, 'formats': '["parquet", "jsonl"]', 'tags_json': '{}'}
        values = tag_distribution([dataset], 'file_format')
        by_name = {item['name']: item for item in values}
        self.assertEqual(by_name['parquet']['count_share'], 0.5)
        self.assertEqual(by_name['parquet']['size'], 250)
        self.assertEqual(by_name['parquet']['size_share'], 0.5)
        self.assertEqual(by_name['jsonl']['count_share'], 0.5)
        self.assertEqual(by_name['jsonl']['size'], 250)

    def test_confidences_are_normalized_only_after_threshold_filter(self):
        dataset = {
            'tags_json': json.dumps({'discipline': ['历史', '法学', '物理学']}),
            'metadata_details_json': json.dumps({'tag_details': {'discipline': [
                {'value': '历史', 'confidence': 0.9},
                {'value': '法学', 'confidence': 0.6},
                {'value': '物理学', 'confidence': 0.49},
            ]}}),
            'format_bytes_json': '{"jsonl":100}',
        }
        self.assertEqual(TAG_CONFIDENCE_THRESHOLD, 0.5)
        by_name = {item['name']: item for item in tag_distribution([dataset], 'discipline')}
        self.assertAlmostEqual(by_name['历史']['count'], 0.6)
        self.assertAlmostEqual(by_name['法学']['count'], 0.4)
        self.assertAlmostEqual(by_name['历史']['size'], 60)
        self.assertAlmostEqual(by_name['法学']['size'], 40)
        self.assertEqual(by_name['历史']['count_share'], 0.6)
        self.assertEqual(by_name['法学']['size_share'], 0.4)
        self.assertNotIn('物理学', by_name)

    def test_missing_or_invalid_confidence_goes_to_other(self):
        datasets = [
            {'tags_json': '{"domain":["历史"]}', 'metadata_details_json': '{}'},
            {'tags_json': '{"domain":["历史"]}',
             'metadata_details_json': '{"tag_details":{"domain":[{"value":"历史","confidence":"NaN"}]}}'},
        ]
        values = tag_distribution(datasets, 'domain')
        self.assertEqual(len(values), 1)
        self.assertEqual(values[0]['name'], '其他')
        self.assertEqual(values[0]['count'], 2)

    def test_unlabeled_datasets_are_other_and_displayed_shares_total_100(self):
        datasets = [
            {'tags_json': json.dumps({'domain': ['教育', '科技']}),
             'metadata_details_json': json.dumps({'tag_details': {'domain': [
                 {'value': '教育', 'confidence': 0.9}, {'value': '科技', 'confidence': 0.6}]}}),
             'format_bytes_json': '{"jsonl":100}'},
            {'tags_json': json.dumps({'domain': ['科技']}),
             'metadata_details_json': json.dumps({'tag_details': {'domain': [
                 {'value': '科技', 'confidence': 0.8}]}}),
             'format_bytes_json': '{"jsonl":200}'},
            {'tags_json': '{}', 'format_bytes_json': '{"jsonl":300}'},
            {'tags_json': 'not json', 'format_bytes_json': '{"jsonl":400}'},
        ]
        values = {item['name']: item for item in tag_distribution(datasets, 'domain')}
        self.assertEqual(values['其他']['count'], 2)
        self.assertEqual(values['其他']['size'], 700)
        self.assertEqual(sum(item['count'] for item in values.values()), 4)
        self.assertEqual(sum(item['size'] for item in values.values()), 1000)
        self.assertEqual(round(sum(item['count_share'] for item in values.values()), 3), 1.0)
        self.assertEqual(round(sum(item['size_share'] for item in values.values()), 3), 1.0)

    def test_displayed_rounding_and_chart_remainder_still_total_100(self):
        datasets = [
            {'tags_json': json.dumps({'topic': [f'标签{index}']}),
             'metadata_details_json': json.dumps({'tag_details': {'topic': [
                 {'value': f'标签{index}', 'confidence': 0.8}]}}),
             'format_bytes_json': '{"jsonl":1}'} for index in range(11)
        ]
        values = tag_distribution(datasets, 'topic')
        self.assertEqual(sum(round(item['count_share'] * 100, 1) for item in values), 100.0)
        self.assertEqual(sum(round(item['size_share'] * 100, 1) for item in values), 100.0)
        chart = dashboard_chart_options('topic', values, 'count')
        self.assertEqual(sum(item['value'] for item in chart['series'][0]['data']), 11)
        self.assertEqual(chart['xAxis']['data'][-1], '其余标签')


if __name__ == '__main__':
    unittest.main()
