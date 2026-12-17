from __future__ import annotations

import json
import tempfile
import threading
import unittest
from io import BytesIO
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.config import Config, InitialEndpointGroup, PROJECT_DIR, load_config, validate_dataset_root
from app.database import Database
from app.llm_groups import group_completion, parse_endpoints
from app.lineage import match_dataset, filter_lineage_items, lineage_search_with_ancestors
from app.dataset_filters import dataset_hit, facet_counts, facet_dimension_counts, level_hit
from app.metadata import METADATA_INPUT_TOKEN_BUDGET, _estimated_tokens, enrich_dataset
from app.metadata_profile import summarize
from app.manual_datasets import (build_manual_ai_draft, delete_manual_dataset,
                                 delete_registered_dataset,
                                 manual_datasets, save_manual_dataset)
from app.readers import format_text_preview, sample_file
from app.scanner import ScanCancelled, scan_root
from app.scan_assist import screen_candidates
from app.services import PlatformService
from app.ui_lineage import _table_fields, _table_column_width


class PlatformTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.root = base / 'datasets'
        (self.root / 'corpus' / 'data' / 'train').mkdir(parents=True)
        (self.root / 'corpus' / 'data' / 'train' / 'part.jsonl').write_text(
            '\n'.join(json.dumps({'text': f'example {i}'}) for i in range(20)), encoding='utf-8')
        (self.root / 'corpus' / 'README.md').write_text('Test corpus', encoding='utf-8')
        (self.root / 'excluded').mkdir()
        (self.root / 'excluded' / 'part.jsonl').write_text('{"text":"exclude"}\n', encoding='utf-8')
        self.config = Config(base, base / 'db.sqlite3', base / 'users', '127.0.0.1', 8790, 300, 60,
                             65536, 65536, (str(self.root),), '', '', 30)
        self.service = PlatformService(Database(self.config.database), self.config)
        self.alice = self.service.register('alice', 'strong-password-123')
        self.bob = self.service.register('bob_1', 'different-password-123')

    def test_user_isolation_and_tree(self):
        self.assertIsNone(self.service.login('alice', 'wrong'))
        self.assertEqual(self.service.login('alice', 'strong-password-123'), self.alice)
        self.service.add_rule(self.alice, str(self.root / 'excluded'), 'deny')
        self.service.scan(self.alice)
        items = self.service.datasets(self.alice)
        self.assertTrue(items)
        by_id = {item['id']: item for item in items}
        for item in items:
            self.assertTrue(Path(item['path']).is_dir())
            self.assertIn(item['level'], range(1, 5))
            if item['parent_id']:
                self.assertIn(Path(by_id[item['parent_id']]['path']), Path(item['path']).parents)
        self.assertFalse(any('excluded' in item['path'] for item in items))
        self.assertTrue(any(item['name'] == 'corpus' for item in items))
        self.assertEqual({row['id'] for row in self.service.datasets(self.bob)}, set(by_id))
        self.assertTrue(self.service.dashboard(self.alice)['total_bytes'] > 0)
        self.assertTrue(self.service.search_raw_tree(self.alice, str(self.root), 'part.jsonl')['paths'])
        with self.assertRaises(PermissionError):
            self.service.raw_children(self.alice, str(self.root / 'excluded'))
        with self.assertRaisesRegex(ValueError, '原始数据集只读'):
            self.service.add_root(self.alice, self.temp.name)

    def test_scan_only_creates_l1_at_root_direct_children(self):
        top = self.root / 'orphan-parent'
        leaf = top / 'leaf'
        leaf.mkdir(parents=True)
        (leaf / 'part.jsonl').write_text('{"text":"example"}\n', encoding='utf-8')
        root_id = next(row['id'] for row in self.service.roots(self.alice)
                       if row['path'] == str(self.root.resolve()))

        result = scan_root(
            self.service.db, self.alice, root_id, str(self.root), 60,
            candidate_filter=lambda items: {str(top.resolve())},
        )

        datasets = self.service.datasets(self.alice)
        paths = {item['path'] for item in datasets}
        self.assertNotIn(str(leaf.resolve()), paths)
        self.assertEqual(result['datasets'], len(datasets))
        self.assertTrue(all(Path(item['path']).parent == self.root.resolve()
                            for item in datasets
                            if item['level'] == 1))

    def test_lineage_excel_import_hierarchy_and_dataset_matching(self):
        from openpyxl import Workbook

        self.service.scan(self.alice)
        dataset = next(item for item in self.service.datasets(self.alice)
                       if item['path'] == str((self.root / 'corpus').resolve()))
        child_dataset = next(item for item in self.service.datasets(self.alice)
                             if item['path'] == str((self.root / 'corpus' / 'data' / 'train').resolve()))
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = '独立数据集'
        sheet.append(['分类', '语言', '数据集名', '版本说明', '子数据集说明', '格式',
                      '文件大小', '保存路径（水土 开发机共享目录）', '原始来源目录',
                      '质量评分', '去重计算'])
        sheet.append(['', '', '', '', '', '', '', '', '', '是否“常规op评分”', '是否“minhash去重”'])
        sheet.append(['web', '中文', '自定义原始集A', '基础评分', '总计', 'jsonl', '1GB',
                      dataset['path'], '', '是', ''])
        sheet.append(['', '', '', '基础评分->minhash去重', 'train', 'jsonl', '800MB',
                      child_dataset['path'], dataset['path'], '是', '是'])
        sheet.merge_cells('A3:A4')
        sheet.merge_cells('B3:B4')
        sheet.merge_cells('C3:C4')
        payload = BytesIO()
        workbook.save(payload)

        progress = []
        report = self.service.import_lineage(
            self.alice, 'lineage.xlsx', payload.getvalue(), progress=progress.append)
        self.assertEqual((report['rows'], report['matched'], report['unmatched']), (2, 2, 0))
        self.assertFalse(report['llm_used'])
        rows = self.service.lineage_items(self.alice)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]['matched_dataset_id'], child_dataset['id'])
        self.assertEqual(rows[1]['matched_dataset_id'], child_dataset['id'])
        self.assertEqual(rows[1]['parent_item_id'], rows[0]['id'])
        self.assertEqual(rows[1]['current_step'], 'minhash去重')
        self.assertEqual(rows[1]['parent_method'], 'source_path')
        self.assertEqual([event['stage'] for event in progress if event['type'] == 'row'
                          and event['key'] == '独立数据集:4'], ['matching', 'success'])
        self.assertFalse(self.service.lineage_items(self.bob))
        matched_id, method = match_dataset(dataset['path'], [
            {'id': 99, 'path': dataset['path'] + '/deeper'}])
        self.assertEqual((matched_id, method), (99, 'descendant'))
        self.assertEqual(match_dataset(dataset['path'] + '/not-registered',
                                       [{'id': 99, 'path': dataset['path']}]), (None, ''))
        self.assertEqual(match_dataset(dataset['path'], [
            {'id': 98, 'path': dataset['path'] + '/left'},
            {'id': 99, 'path': dataset['path'] + '/right'}]), (None, 'ambiguous'))

        group_id = self.service.save_endpoint_group(
            self.alice, 'lineage', 'test-model', '', ['http://localhost:8000/v1'])
        answer = json.dumps({'links': [
            {'row': 3, 'parent_row': None, 'current_step': '基础评分', 'reason': '原始节点'},
            {'row': 4, 'parent_row': None, 'current_step': 'MinHash 去重',
             'reason': '模型错误地遗漏了上游'},
        ]}, ensure_ascii=False)
        with patch('app.lineage.group_completion', return_value=(answer, 'test-model')):
            llm_report = self.service.import_lineage(
                self.alice, 'lineage-llm.xlsx', payload.getvalue(), group_id)
        self.assertTrue(llm_report['llm_used'])
        self.assertEqual(llm_report['llm_resolved'], 2)
        llm_rows = self.service.lineage_items(self.alice)
        self.assertEqual(llm_rows[1]['parent_method'], 'source_path')
        self.assertEqual(llm_rows[1]['parent_item_id'], llm_rows[0]['id'])
        self.assertEqual(llm_rows[1]['current_step'], 'MinHash 去重')

        fallback_events = []
        with patch('app.lineage.group_completion', side_effect=RuntimeError('endpoint offline')):
            fallback = self.service.import_lineage(
                self.alice, 'lineage-fallback.xlsx', payload.getvalue(), group_id,
                fallback_events.append)
        self.assertEqual(len(fallback['llm_failures']), 2)
        fallback_rows = self.service.lineage_items(self.alice)
        self.assertEqual(fallback_rows[1]['parent_item_id'], fallback_rows[0]['id'])
        self.assertEqual(fallback_rows[1]['parent_method'], 'source_path')
        self.assertTrue(any(event.get('stage') == 'recognizing' for event in fallback_events))
        self.assertTrue(any(event.get('stage') == 'success' for event in fallback_events))

    def test_lineage_server_file_import_is_confined_to_inbox(self):
        from openpyxl import Workbook

        workbook = Workbook()
        sheet = workbook.active
        sheet.append(['数据集名', '版本说明', '保存路径', '上游来源目录'])
        sheet.append(['', '', '', ''])
        sheet.append(['服务器导入集', '清洗', '/server/output', '/server/input'])
        inbox = self.service.lineage_import_directory()
        server_file = inbox / 'server-lineage.xlsx'
        workbook.save(server_file)

        report = self.service.import_lineage_server_file(
            self.alice, 'server-lineage.xlsx')
        self.assertEqual(report['rows'], 1)
        self.assertEqual(self.service.lineage_items(self.alice)[0]['dataset_name'], '服务器导入集')

        outside = Path(self.temp.name) / 'outside.xlsx'
        workbook.save(outside)
        with self.assertRaises(PermissionError):
            self.service.import_lineage_server_file(self.alice, str(outside))
        link = inbox / 'escape.xlsx'
        link.symlink_to(outside)
        with self.assertRaises(PermissionError):
            self.service.import_lineage_server_file(self.alice, str(link))
        with self.assertRaises(ValueError):
            self.service.import_lineage_server_file(self.alice, 'missing.xlsx')

    def test_lineage_same_version_rows_merge_and_preserve_excel_fields(self):
        from openpyxl import Workbook

        self.service.scan(self.alice)
        dataset = next(item for item in self.service.datasets(self.alice)
                       if item['path'] == str((self.root / 'corpus').resolve()))
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = '导入测试'
        sheet.append(['数据集名', '版本说明', '子数据集说明', '保存路径',
                      '原始来源目录', '备注', '任务提交指令'])
        sheet.append(['', '', '', '', '', '', ''])
        sheet.append(['原始集', '清洗->评分', '子集 A', dataset['path'], '', '备注 A', 'run-a'])
        sheet.append(['原始集', '清洗->评分', '子集 B', dataset['path'], '', '备注 B', 'run-b'])
        sheet.append(['原始集', '清洗->评分->去重', '子集 C',
                      str(self.root / 'other'), dataset['path'], '', 'run-c'])
        payload = BytesIO()
        workbook.save(payload)
        report = self.service.import_lineage(self.alice, 'merged.xlsx', payload.getvalue())
        self.assertEqual(report['rows'], 2)
        rows = self.service.lineage_items(self.alice)
        self.assertEqual(rows[0]['row_numbers'], [3, 4])
        self.assertEqual(rows[0]['subset_name'], '子集 A\n子集 B')
        self.assertEqual([row['fields']['任务提交指令'] for row in rows[0]['raw_rows']],
                         ['run-a', 'run-b'])
        self.assertEqual(rows[0]['details']['备注'], '备注 A\n备注 B')
        self.assertEqual(rows[1]['parent_item_id'], rows[0]['id'])
        self.service.set_lineage_links(self.alice, rows[1]['id'], dataset['id'],
                                       rows[0]['id'], dataset['id'])
        linked = self.service.lineage_items(self.alice)[1]
        self.assertEqual(linked['match_method'], 'manual')
        self.assertEqual(linked['upstream_dataset_id'], dataset['id'])
        self.service.rematch_lineage(self.alice)
        self.assertEqual(self.service.lineage_items(self.alice)[1]['matched_dataset_id'], dataset['id'])

    def test_lineage_inferred_ingestion_and_manual_node_operations(self):
        from openpyxl import Workbook

        self.service.scan(self.alice)
        corpus = str((self.root / 'corpus').resolve())
        output = str((self.root / 'corpus' / 'data' / 'train').resolve())
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(['数据集名', '版本说明', '保存路径', '上游来源目录', '备注'])
        sheet.append(['', '', '', '', ''])
        sheet.append(['起始集', '原始入库->质量评分', output, corpus, '来自线上 Excel'])
        payload = BytesIO()
        workbook.save(payload)
        self.service.import_lineage(self.alice, 'no-ingestion.xlsx', payload.getvalue())
        original = self.service.lineage_items(self.alice)[0]
        tree = self.service.lineage_tree_items(self.alice)
        self.assertEqual(len(tree), 2)
        inferred = next(item for item in tree if item['node_origin'] == 'inferred')
        self.assertEqual(inferred['storage_path'], corpus)
        self.assertEqual(original['source_path'], corpus)
        self.assertEqual(inferred['version'], '原始入库')
        self.assertEqual(next(item for item in tree if item['id'] == original['id'])['parent_item_id'],
                         inferred['id'])
        self.assertEqual(len(self.service.lineage_tree_items(self.alice)), 2)
        self.assertFalse(self.service.lineage_tree_items(self.bob))

        child_id = self.service.create_lineage_node(
            self.alice, original['id'], 'child',
            {'数据集名': '起始集', '版本说明': '质量评分->去重', '保存路径': output,
             '备注': '人工添加'})
        sibling_id = self.service.create_lineage_node(
            self.alice, child_id, 'sibling',
            {'数据集名': '起始集', '版本说明': '质量评分->分支', '保存路径': output})
        rows = {item['id']: item for item in self.service.lineage_tree_items(self.alice)}
        self.assertEqual(rows[child_id]['parent_item_id'], original['id'])
        self.assertEqual(rows[sibling_id]['parent_item_id'], original['id'])
        self.assertEqual(rows[child_id]['source_path'], output)
        with self.assertRaises(ValueError):
            self.service.delete_lineage_node(self.bob, child_id)
        self.service.save_lineage_node(
            self.alice, child_id,
            {'版本说明': '质量评分->精确去重', '保存路径': output, '备注': '已校正'})
        updated = {item['id']: item for item in self.service.lineage_tree_items(self.alice)}[child_id]
        self.assertEqual(updated['current_step'], '精确去重')
        self.assertEqual(updated['display_fields']['备注'], '已校正')
        grandchild_id = self.service.create_lineage_node(
            self.alice, child_id, 'child', {'版本说明': '再次处理', '保存路径': output})
        self.service.delete_lineage_node(self.alice, child_id)
        remaining = {item['id']: item for item in self.service.lineage_tree_items(self.alice)}
        self.assertNotIn(child_id, remaining)
        self.assertEqual(remaining[grandchild_id]['parent_item_id'], original['id'])
        self.service.delete_lineage_node(self.alice, inferred['id'])
        without_origin = self.service.lineage_tree_items(self.alice)
        self.assertFalse(any(item['node_origin'] == 'inferred' for item in without_origin))

    def test_lineage_matching_prioritizes_finest_level(self):
        datasets = [
            {'id': 1, 'path': '/data', 'level': 1},
            {'id': 2, 'path': '/data/a', 'level': 4},
            {'id': 3, 'path': '/data/b', 'level': 3},
        ]
        self.assertEqual(match_dataset('/data', datasets), (2, 'descendant'))
        self.assertEqual(match_dataset('/data', datasets + [
            {'id': 4, 'path': '/data/c', 'level': 4}]), (3, 'descendant'))

    def test_lineage_llm_normalizes_then_links_per_dataset(self):
        from openpyxl import Workbook

        workbook = Workbook()
        sheet = workbook.active
        sheet.append(['数据集名', '版本说明', '保存路径', '原始来源目录'])
        sheet.append(['', '', '', ''])
        sheet.append(['集 A', '基础评分', '/tmp/a', ''])
        sheet.append(['集 A', '基础评分、PPL', '/tmp/b', ''])
        sheet.append(['集 B', '清洗', '/tmp/c', ''])
        payload = BytesIO()
        workbook.save(payload)
        group_id = self.service.save_endpoint_group(
            self.alice, 'lineage-parallel', 'test-model', '',
            ['http://localhost:8001/v1', 'http://localhost:8002/v1'])
        barriers = {'normalize': threading.Barrier(2), 'links': threading.Barrier(2)}
        calls = []

        def fake_completion(_db, _config, _user, _group, messages, **_kwargs):
            request = json.loads(messages[1]['content'])
            rows = request['rows']
            stage = 'normalize' if '规范步骤边界' in messages[0]['content'] else 'links'
            barriers[stage].wait(timeout=3)
            calls.append((stage, request['dataset_name']))
            if stage == 'normalize':
                normalized = [{'row': row['row'],
                               'steps': (['基础评分', 'PPL'] if row['row'] == 4 else
                                         ['基础评分'] if row['row'] == 3 else ['清洗'])}
                              for row in rows]
                return json.dumps({'rows': normalized}, ensure_ascii=False), 'test-model'
            return json.dumps({'links': []}), 'test-model'

        with patch('app.lineage.group_completion', side_effect=fake_completion):
            report = self.service.import_lineage(
                self.alice, 'irregular.xlsx', payload.getvalue(), group_id)
        self.assertEqual(report['llm_normalized'], 3)
        self.assertEqual(len(calls), 4)
        rows = self.service.lineage_items(self.alice)
        self.assertEqual(rows[1]['current_step'], 'PPL')
        self.assertEqual(rows[1]['version'], '基础评分、PPL')
        self.assertEqual(rows[1]['raw_rows'][0]['fields']['版本说明'], '基础评分、PPL')
        self.assertEqual(rows[1]['parent_item_id'], rows[0]['id'])
        self.assertEqual(rows[1]['parent_method'], 'version')

    def test_lineage_search_only_matches_item_fields(self):
        items = [
            {'dataset_name': '原始 A', 'current_step': '清洗', 'display_fields': {'备注': '已完成'}},
            {'dataset_name': '原始 B', 'current_step': '去重', 'display_fields': {'备注': '待检查'}},
        ]
        self.assertEqual(filter_lineage_items(items, '原始 A 已完成'), [items[0]])
        self.assertEqual(filter_lineage_items(items, '去重'), [items[1]])
        self.assertEqual(filter_lineage_items(items, '不存在'), [])

    def test_lineage_search_includes_only_matching_branch_ancestors(self):
        items = [
            {'id': 1, 'parent_item_id': None, 'dataset_name': '集 A',
             'current_step': '原始入库', 'display_fields': {}},
            {'id': 2, 'parent_item_id': 1, 'dataset_name': '集 A',
             'current_step': '清洗', 'display_fields': {}},
            {'id': 3, 'parent_item_id': 2, 'dataset_name': '集 A',
             'current_step': '目标去重', 'display_fields': {}},
            {'id': 4, 'parent_item_id': 1, 'dataset_name': '集 A',
             'current_step': '无关分支', 'display_fields': {}},
            {'id': 5, 'parent_item_id': None, 'dataset_name': '集 B',
             'current_step': '其他', 'display_fields': {}},
        ]
        shown, matches = lineage_search_with_ancestors(items, '目标去重')
        self.assertEqual([item['id'] for item in shown], [1, 2, 3])
        self.assertEqual(matches, {3})
        self.assertEqual(lineage_search_with_ancestors(items, '不存在'), ([], set()))

    def test_lineage_compact_columns_and_widths(self):
        source_fields = ['数据集名', '文件大小', '保存路径（开发机目录）', '备注', '上游来源目录']
        self.assertEqual(_table_fields(source_fields, False), [
            ('数据集名', '数据集名', 'dataset_name'),
            ('文件大小', '大小', 'size_text'),
            ('保存路径（开发机目录）', '保存路径', 'storage_path'),
        ])
        self.assertEqual(len(_table_fields(source_fields, True)), len(source_fields))
        self.assertLessEqual(_table_column_width('保存路径', ['/very/long/' * 30],
                                                   maximum=280), 280)

    def test_manual_dataset_crud_isolation_and_scan_protection(self):
        path = str(self.root / 'corpus')
        dataset_id = save_manual_dataset(self.service, self.alice, dataset_id=None, path=path,
                                         name='手动语料', description='人工说明',
                                         tags={'domain': ['教育'], 'content_form': ['自然语言正文']})
        item = self.service.dataset(self.alice, dataset_id)
        self.assertEqual(item['discovery_source'], 'manual')
        self.assertEqual(json.loads(item['tags_json'])['domain'], ['教育'])
        self.assertEqual(len(manual_datasets(self.service, self.bob)), 1)
        with self.service.db.connect() as conn:
            conn.execute('DELETE FROM user_root_permissions WHERE user_id=?', (self.bob,))
        with self.assertRaises(ValueError):
            delete_manual_dataset(self.service, self.bob, dataset_id)
        self.service.save_scan_options(self.alice, False, None, skip_existing=False)
        self.service.scan(self.alice)
        self.assertEqual(self.service.dataset(self.alice, dataset_id)['name'], '手动语料')
        save_manual_dataset(self.service, self.alice, dataset_id=dataset_id, path=path,
                            name='改名', description='新说明', tags={'language': ['中文']})
        self.assertEqual(self.service.dataset(self.alice, dataset_id)['name'], '改名')
        delete_manual_dataset(self.service, self.alice, dataset_id)
        self.assertFalse(manual_datasets(self.service, self.alice))

    def test_selected_registration_delete_keeps_files_and_children(self):
        source_file = self.root / 'corpus' / 'data' / 'train' / 'part.jsonl'
        original_content = source_file.read_bytes()
        self.service.scan(self.alice)
        item = next(row for row in self.service.datasets(self.alice) if row['name'] == 'corpus')
        children = [row['id'] for row in self.service.datasets(self.alice)
                    if row['parent_id'] == item['id']]
        group_id = self.service.create_group(self.alice, 'Temporary')
        self.service.add_group_item(self.alice, group_id, item['path'], 'dataset')
        with self.service.db.connect() as conn:
            conn.execute('DELETE FROM user_root_permissions WHERE user_id=?', (self.bob,))
        with self.assertRaises(ValueError):
            delete_registered_dataset(self.service, self.bob, item['id'])

        endpoint_group = self.service.save_endpoint_group(
            self.alice, 'metadata', 'test-model', '', ['http://localhost:8000/v1'])
        self.service.save_metadata_options(self.alice, endpoint_group, False, 'missing')
        self.service.enqueue_metadata(self.alice, [item['id']])
        with self.assertRaisesRegex(ValueError, '元数据任务'):
            delete_registered_dataset(self.service, self.alice, item['id'])
        self.service.terminate_metadata(self.alice)

        delete_registered_dataset(self.service, self.alice, item['id'])
        self.assertTrue(Path(item['path']).is_dir())
        self.assertEqual(source_file.read_bytes(), original_content)
        self.assertIsNone(self.service.db.one('SELECT id FROM datasets WHERE id=?', (item['id'],)))
        self.assertTrue(all(self.service.dataset(self.alice, child_id)['parent_id'] is None
                            for child_id in children))
        self.assertFalse(self.service.groups(self.alice)[0]['items'])

    def test_dataset_roots_cannot_overlap_platform_storage(self):
        with self.assertRaisesRegex(ValueError, '原始数据集只读'):
            validate_dataset_root(self.config, self.config.project_dir)
        with self.assertRaisesRegex(ValueError, '原始数据集只读'):
            validate_dataset_root(self.config, self.config.artifacts / 'future-user')
        with self.assertRaisesRegex(ValueError, '原始数据集只读'):
            PlatformService(self.service.db, replace(self.config, initial_roots=(str(self.config.project_dir),)))
        with self.assertRaisesRegex(ValueError, '原始数据集只读'):
            self.service.add_root(self.alice, str(self.config.artifacts))

    def test_load_config_rejects_source_containing_storage_before_writing(self):
        config_path = Path(self.temp.name) / 'unsafe-config.yaml'
        config_path.write_text(f'dataset_roots:\n  - {PROJECT_DIR}\n', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, '原始数据集只读'):
            load_config(config_path)

    def test_manual_ai_build_is_only_a_draft(self):
        payload = {'description': 'AI 生成的介绍', 'tags': {'domain': ['教育']},
                   'tag_details': {'domain': [{'value': '教育', 'confidence': 0.9,
                                               'sources': ['readme'], 'evidence': ['Test corpus'],
                                               'inherited': False}]}}
        with patch('app.manual_datasets.group_completion',
                   return_value=(json.dumps(payload, ensure_ascii=False), 'mock-model')):
            draft = build_manual_ai_draft(self.service, self.alice, str(self.root / 'corpus'),
                                          '测试语料', 1)
        self.assertEqual(draft['description'], 'AI 生成的介绍')
        self.assertEqual(draft['tags']['domain'], ['教育'])
        self.assertEqual(manual_datasets(self.service, self.alice), [])

    def test_registration_errors_are_specific(self):
        with self.assertRaisesRegex(ValueError, '密码至少需要 8 位'):
            self.service.register('short_pw', '1234567')
        with self.assertRaisesRegex(ValueError, '用户名已存在'):
            self.service.register('alice', 'another-password')

    def test_username_supports_dot(self):
        user_id = self.service.register('Zhiliang.Jin', 'strong-password-123')
        self.assertEqual(self.service.login('zhiliang.jin', 'strong-password-123'), user_id)
        self.assertEqual(self.service.login(' ZHILIANG.JIN ', 'strong-password-123'), user_id)

    def test_username_rejects_invalid_dot_positions(self):
        for username in ('.alice', 'alice.', 'alice..jin'):
            with self.subTest(username=username):
                with self.assertRaisesRegex(ValueError, '句点不能在首尾或连续出现'):
                    self.service.register(username, 'strong-password-123')

    def test_login_only_disables_registration_but_preserves_existing_login(self):
        locked = PlatformService(self.service.db, replace(self.config, login_only=True))
        self.assertEqual(locked.login('alice', 'strong-password-123'), self.alice)
        with self.assertRaisesRegex(ValueError, '关闭自助注册'):
            locked.register('new_user', 'strong-password-123')
        self.assertIsNone(self.service.db.one('SELECT id FROM users WHERE username=?', ('new_user',)))

    def test_login_only_yaml_defaults_off_and_validates_boolean(self):
        config_file = Path(self.temp.name) / 'login_only.yaml'
        config_file.write_text('{}\n', encoding='utf-8')
        self.assertFalse(load_config(config_file).login_only)
        self.assertEqual(load_config(config_file).management_password, '')
        config_file.write_text('auth:\n  login_only: true\n', encoding='utf-8')
        self.assertTrue(load_config(config_file).login_only)
        config_file.write_text('auth:\n  management_password: ops-secret\n', encoding='utf-8')
        self.assertEqual(load_config(config_file).management_password, 'ops-secret')
        config_file.write_text('auth:\n  login_only: "false"\n', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'auth.login_only'):
            load_config(config_file)
        config_file.write_text('auth:\n  management_password: 123456\n', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'auth.management_password'):
            load_config(config_file)

    def test_management_password_is_optional_and_compared_exactly(self):
        self.assertFalse(self.service.verify_management_password(''))
        self.assertFalse(self.service.verify_management_password('ops-secret'))
        protected = PlatformService(
            self.service.db, replace(self.config, management_password='ops-secret'))
        self.assertTrue(protected.verify_management_password('ops-secret'))
        self.assertFalse(protected.verify_management_password('OPS-SECRET'))
        self.assertFalse(protected.verify_management_password(''))

    def test_yaml_initial_endpoint_group_validation(self):
        config_file = Path(self.temp.name) / 'preset.yaml'
        config_file.write_text('''vllm:
  endpoint_groups:
    - name: team-vllm
      model: test-model
      api_key: test-key
      disable_thinking: true
      endpoints:
        - http://127.0.0.1:8000/v1/chat/completions
        - http://127.0.0.1:8001/v1/chat/completions
''', encoding='utf-8')
        preset = load_config(config_file).initial_endpoint_groups[0]
        self.assertEqual((preset.name, preset.model, len(preset.endpoints), preset.disable_thinking),
                         ('team-vllm', 'test-model', 2, True))
        config_file.write_text('''vllm:
  endpoint_groups:
    - name: broken
      model: test
      endpoints: [not-a-url]
''', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, '预制 Endpoint Group'):
            load_config(config_file)

    def test_initial_endpoint_groups_seed_once_per_user(self):
        preset = InitialEndpointGroup('team-vllm', 'test-model', 'test-key',
                                      ('http://127.0.0.1:8000/v1/chat/completions',), True)
        config = replace(self.config, initial_endpoint_groups=(preset,))
        self.service.save_endpoint_group(self.bob, 'team-vllm', 'existing-model', '',
                                         ['http://127.0.0.1:9001/v1/chat/completions'])
        seeded = PlatformService(self.service.db, config)
        groups = seeded.endpoint_groups(self.alice)
        self.assertEqual(len(groups), 1)
        self.assertEqual((groups[0]['model'], groups[0]['api_key'], groups[0]['disable_thinking']),
                         ('test-model', 'test-key', 1))
        self.assertEqual(len(seeded.endpoint_groups(self.bob)), 1)
        self.assertEqual(seeded.endpoint_groups(self.bob)[0]['model'], 'existing-model')
        new_user = seeded.register('charlie', 'strong-password-123')
        self.assertEqual(len(seeded.endpoint_groups(new_user)), 1)
        seeded.save_endpoint_group(self.alice, 'team-vllm', 'custom-model', '',
                                   ['http://127.0.0.1:9000/v1/chat/completions'], groups[0]['id'])
        seeded.delete_endpoint_group(self.bob, seeded.endpoint_groups(self.bob)[0]['id'])
        restarted = PlatformService(self.service.db, config)
        self.assertEqual(restarted.endpoint_groups(self.alice)[0]['model'], 'custom-model')
        self.assertEqual(restarted.endpoint_groups(self.bob), [])

    def test_scan_can_be_stopped_without_changing_current_root(self):
        self.service.scan(self.alice)
        before = [(item['id'], item['path'], item['status']) for item in self.service.datasets(self.alice)]
        root_id = self.service.roots(self.alice)[0]['id']
        with self.assertRaises(ScanCancelled):
            scan_root(self.service.db, self.alice, root_id, str(self.root), 60,
                      cancelled=lambda: True)
        self.assertEqual(before, [(item['id'], item['path'], item['status'])
                                  for item in self.service.datasets(self.alice)])
        self.assertFalse(self.service.cancel_scan(self.bob))

        def stop_during_scan(*args, **kwargs):
            self.assertTrue(self.service.cancel_scan(self.alice))
            raise ScanCancelled('用户已终止路径扫描')

        with patch('app.services.scan_root', side_effect=stop_during_scan):
            result = self.service.scan(self.alice)
        self.assertTrue(result[-1]['terminated'])
        self.assertEqual(self.service.scan_status(self.alice)['phase'], 'terminated')
        self.assertFalse(self.service.scan_status(self.alice)['resumable'])
        self.assertFalse(self.service.cancel_scan(self.alice))

    def test_scan_resume_skips_completed_roots_even_after_service_recreation(self):
        second_root = (self.root / 'excluded').resolve()
        self.service.add_root(self.alice, str(second_root))
        calls = []

        def first_pass(db, user_id, root_id, root_path, *args, **kwargs):
            calls.append(root_path)
            if root_path == str(second_root):
                self.service.pause_scan(self.alice)
                raise ScanCancelled('stop')
            return {'root': root_path, 'datasets': 1, 'new_dataset_ids': []}

        with patch('app.services.scan_root', side_effect=first_pass):
            outcome = self.service.scan(self.alice)
        self.assertTrue(outcome[-1].get('paused'), (calls, outcome, self.service.roots(self.alice)))
        self.assertEqual(calls, [str(self.root.resolve()), str(second_root)])
        recovered = PlatformService(Database(self.config.database), self.config)
        self.assertEqual(recovered.scan_status(self.alice)['phase'], 'paused')
        with patch('app.services.scan_root', return_value={
                'root': str(second_root), 'datasets': 1, 'new_dataset_ids': []}) as run:
            result = recovered.resume_scan(self.alice)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[3], str(second_root))
        self.assertEqual(len(result), 2)
        self.assertFalse(recovered.scan_status(self.alice)['resumable'])

    def test_terminating_paused_scan_discards_checkpoint(self):
        def pause(*args, **kwargs):
            self.assertTrue(self.service.pause_scan(self.alice))
            raise ScanCancelled('pause')

        with patch('app.services.scan_root', side_effect=pause):
            self.assertTrue(self.service.scan(self.alice)[-1]['paused'])
        self.assertTrue(self.service.scan_status(self.alice)['resumable'])
        self.assertTrue(self.service.terminate_scan(self.alice))
        self.assertFalse(self.service.scan_status(self.alice)['resumable'])
        with self.assertRaisesRegex(ValueError, '没有可继续'):
            self.service.resume_scan(self.alice)

    def test_termination_checkpoint_is_cleaned_after_restart(self):
        def pause(*args, **kwargs):
            self.service.pause_scan(self.alice)
            raise ScanCancelled('pause')

        with patch('app.services.scan_root', side_effect=pause):
            self.service.scan(self.alice)
        with self.service.db.connect() as conn:
            conn.execute("UPDATE scan_checkpoints SET status='terminating' WHERE user_id=?",
                         (self.alice,))
        recovered = PlatformService(Database(self.config.database), self.config)
        self.assertEqual(recovered.scan_status(self.alice)['phase'], 'terminated')
        self.assertFalse(recovered.scan_status(self.alice)['resumable'])
        self.assertIsNone(recovered.db.one('SELECT * FROM scan_checkpoints WHERE user_id=?',
                                           (self.alice,)))

    def test_whitelist_and_import_export(self):
        self.service.add_rule(self.alice, str(self.root / 'corpus' / 'data'), 'allow')
        self.service.scan(self.alice)
        self.assertTrue(any(item['discovery_source'] == 'allow' for item in self.service.datasets(self.alice)))
        payload = self.service.export_registry(self.alice)
        report = self.service.import_registry(self.bob, payload)
        self.assertEqual(report['missing'], [])
        self.assertTrue(self.service.datasets(self.bob))
        self.assertEqual(self.service.import_registry(self.bob, json.dumps({
            'version': 1, 'roots': [self.temp.name], 'allow': [], 'deny': [],
            'datasets': [{'path': str(self.root / 'absent')}],
        }).encode())['missing'], sorted([str((self.root / 'absent').resolve()), str(Path(self.temp.name).resolve())]))

    def test_snapshot_restore_does_not_rescan(self):
        self.service.scan(self.alice)
        original = self.service.datasets(self.alice)
        with self.service.db.connect() as conn:
            conn.execute('UPDATE datasets SET metadata_details_json=? WHERE id=?',
                         (json.dumps({'schema_version': '1.0', 'run_id': 42}), original[0]['id']))
        payload = self.service.export_registry(self.alice)
        with patch.object(self.service, 'scan', side_effect=AssertionError('snapshot must not rescan')):
            report = self.service.import_registry(self.bob, payload)
        restored = self.service.datasets(self.bob)
        self.assertEqual(report['missing'], [])
        self.assertEqual(len(restored), len(original))
        self.assertEqual({item['path'] for item in restored}, {item['path'] for item in original})
        self.assertTrue(all(Path(item['path']).is_dir() for item in restored))
        restored_details = json.loads(next(item['metadata_details_json'] for item in restored
                                           if item['path'] == original[0]['path']))
        self.assertEqual(restored_details['schema_version'], '1.0')
        self.assertNotIn('run_id', restored_details)

    def test_endpoint_group_round_robin(self):
        self.assertEqual(parse_endpoints('endpoints:\n  - "http://localhost:8000/v1/chat/completions"\n'
                                         '  - "http://localhost:8001/v1/chat/completions"'),
                         ['http://localhost:8000/v1/chat/completions', 'http://localhost:8001/v1/chat/completions'])
        self.assertEqual(parse_endpoints('http://localhost:8000/v1\nhttp://localhost:8001/v1'),
                         ['http://localhost:8000/v1', 'http://localhost:8001/v1'])
        group_id = self.service.save_endpoint_group(self.alice, 'local', 'test-model', '',
                                                    ['http://localhost:8000/v1', 'http://localhost:8001/v1'])
        self.service.save_scan_options(self.alice, True, group_id)
        calls = []

        def fake_request(url, model, key, messages, timeout, **kwargs):
            calls.append(url)
            return 'OK'

        with patch('app.llm_groups.request_completion', side_effect=fake_request):
            for _ in range(3):
                group_completion(self.service.db, self.config, self.alice, group_id,
                                 [{'role': 'user', 'content': 'test'}])
        self.assertEqual(calls, ['http://localhost:8000/v1', 'http://localhost:8001/v1',
                                 'http://localhost:8000/v1'])
        self.assertEqual(self.service.endpoint_groups(self.bob), [])

    def test_endpoint_probe_uses_sixty_second_http_timeout(self):
        group_id = self.service.save_endpoint_group(
            self.alice, 'probe', 'test-model', '', ['http://localhost:8000/v1'])
        with patch('app.services.request_completion', return_value='OK') as request:
            self.assertEqual(self.service.test_endpoint(self.alice, group_id,
                                                        'http://localhost:8000/v1'), 'OK')
        self.assertEqual(request.call_args.args[4], 60)

    def test_endpoint_group_accepts_5000_and_bounds_failover(self):
        urls = [f'http://endpoint-{index}.example.test:8000/v1' for index in range(5000)]
        self.assertEqual(len(parse_endpoints('\n'.join(urls))), 5000)
        with self.assertRaisesRegex(ValueError, '5000'):
            parse_endpoints('\n'.join(urls + ['http://overflow.example.test:8000/v1']))
        group_id = self.service.save_endpoint_group(self.alice, 'large', 'test-model', '', urls)
        group = next(item for item in self.service.endpoint_groups(self.alice) if item['id'] == group_id)
        self.assertEqual(len(group['endpoints']), 5000)
        with patch('app.llm_groups.request_completion', side_effect=RuntimeError('offline')) as request:
            with self.assertRaisesRegex(RuntimeError, '组内所有 Endpoint 请求失败'):
                group_completion(self.service.db, self.config, self.alice, group_id,
                                 [{'role': 'user', 'content': 'test'}])
        self.assertEqual(request.call_count, 5)

    def test_dashboard_uses_only_l1_datasets(self):
        self.service.scan(self.alice)
        items = self.service.datasets(self.alice)
        l1 = [item for item in items if item['level'] == 1]
        self.assertTrue(l1)
        self.assertGreater(len(items), len(l1))
        child = next(item for item in items if item['level'] > 1)
        with self.service.db.connect() as conn:
            conn.execute('UPDATE datasets SET metadata_updated_at=CURRENT_TIMESTAMP WHERE id=?',
                         (child['id'],))
        stats = self.service.dashboard(self.alice)
        self.assertEqual(stats['dataset_count'], len(l1))
        self.assertEqual(stats['root_dataset_count'], len(l1))
        self.assertEqual(stats['total_bytes'], sum(item['total_bytes'] for item in l1))
        self.assertEqual(stats['file_count'], sum(item['file_count'] for item in l1))
        self.assertEqual(stats['metadata_count'], 0)
        self.assertEqual(stats['by_level'],
                         {level: sum(item['level'] == level for item in items)
                          for level in range(1, 5)})

    def test_dashboard_level_view_uses_exact_level(self):
        self.service.scan(self.alice)
        items = self.service.datasets(self.alice)
        for level in range(1, 5):
            selected = [item for item in items if item['level'] == level]
            stats = self.service.dashboard(self.alice, level)
            self.assertEqual(stats['dataset_count'], len(selected))
            self.assertEqual(stats['total_bytes'], sum(item['total_bytes'] for item in selected))
            self.assertEqual(stats['file_count'], sum(item['file_count'] for item in selected))
            self.assertEqual(stats['by_level'],
                             {current: sum(item['level'] == current for item in items)
                              for current in range(1, 5)})

    def test_group_can_disable_thinking_without_affecting_other_groups(self):
        fast = self.service.save_endpoint_group(
            self.alice, 'fast', 'Qwen/Qwen3.5-35B-A3B', '', ['https://example.com/v1'],
            disable_thinking=True)
        normal = self.service.save_endpoint_group(
            self.alice, 'normal', 'test', '', ['https://example.org/v1'])
        with patch('app.llm_groups.request_completion', return_value='{}') as request:
            group_completion(self.service.db, self.config, self.alice, fast,
                             [{'role': 'user', 'content': 'test'}], timeout_seconds=300)
            self.assertEqual(request.call_args.args[4], 300)
            self.assertTrue(request.call_args.kwargs['disable_thinking'])
            group_completion(self.service.db, self.config, self.alice, normal,
                             [{'role': 'user', 'content': 'test'}])
            self.assertFalse(request.call_args.kwargs['disable_thinking'])

    def test_concurrent_group_requests_claim_distinct_endpoints(self):
        group_id = self.service.save_endpoint_group(
            self.alice, 'parallel', 'test', '',
            ['http://localhost:8000/v1', 'http://localhost:8001/v1'])
        barrier = threading.Barrier(2)

        def request(url, *args, **kwargs):
            barrier.wait(timeout=5)
            return url

        with patch('app.llm_groups.request_completion', side_effect=request):
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(group_completion, self.service.db, self.config,
                                       self.alice, group_id, [{'role': 'user', 'content': 'x'}])
                           for _ in range(2)]
                urls = {future.result(timeout=6)[0] for future in futures}
        self.assertEqual(urls, {'http://localhost:8000/v1', 'http://localhost:8001/v1'})

    def test_scan_llm_batches_use_multiple_endpoints_concurrently(self):
        group_id = self.service.save_endpoint_group(
            self.alice, 'scan-parallel', 'test', '',
            ['http://localhost:8000/v1', 'http://localhost:8001/v1'])
        candidates = [(SimpleNamespace(path=Path(f'/dataset/{i}')), 'auto') for i in range(2)]
        barrier = threading.Barrier(2)
        progress = []

        def complete(*args, **kwargs):
            barrier.wait(timeout=5)
            return '{"decisions":[]}', 'test'

        with patch('app.scan_assist._candidate_input', side_effect=lambda node: {
                'path': str(node.path), 'examples': [{'record': {'text': 'x'}}]}):
            with patch('app.scan_assist.group_completion', side_effect=complete):
                rejected, failures = screen_candidates(
                    self.service.db, self.config, self.alice, group_id, candidates, set(),
                    progress=lambda done, total: progress.append((done, total)))
        self.assertEqual((rejected, failures), ({}, 0))
        self.assertEqual(progress[-1], (2, 2))

    def test_scan_name_batches_use_multiple_endpoints_concurrently(self):
        group_id = self.service.save_endpoint_group(
            self.alice, 'name-parallel', 'test', '',
            ['http://localhost:8000/v1', 'http://localhost:8001/v1'])
        items = [{'id': index, 'name': f'dataset-{index}', 'path': f'/data/{index}',
                  'level': 1, 'name_source': 'path'} for index in range(40)]
        barrier = threading.Barrier(2)
        progress = []

        def complete(*args, **kwargs):
            barrier.wait(timeout=5)
            return '[]', 'test'

        with patch.object(self.service, 'datasets', return_value=items):
            with patch('app.services.group_completion', side_effect=complete):
                self.service.optimize_dataset_names(
                    self.alice, group_id, progress=lambda done, total: progress.append((done, total)))
        self.assertEqual(progress[-1], (40, 40))

    def test_metadata_dispatch_respects_endpoint_parallelism(self):
        self.service.scan(self.alice)
        group_id = self.service.save_endpoint_group(
            self.alice, 'metadata-parallel', 'test', '',
            ['http://localhost:8000/v1', 'http://localhost:8001/v1'])
        self.service.save_metadata_options(self.alice, group_id, False, 'missing')
        self.assertGreaterEqual(self.service.enqueue_metadata(self.alice), 2)
        entered = threading.Barrier(3)
        release = threading.Event()

        def complete(*args, **kwargs):
            entered.wait(timeout=5)
            release.wait(timeout=5)
            return '{}', 'test'

        with patch('app.metadata.group_completion', side_effect=complete):
            try:
                self.assertEqual(self.service.dispatch_metadata_jobs(), 2)
                entered.wait(timeout=5)
                self.assertEqual(self.service.metadata_progress(self.alice)['running'], 2)
                self.assertEqual(self.service.dispatch_metadata_jobs(), 0)
                self.assertEqual(self.service.pause_metadata(self.alice)['running_pause_requested'], 2)
            finally:
                release.set()
                wait(list(self.service._metadata_active), timeout=8)
        self.assertEqual(self.service.metadata_progress(self.alice)['running'], 0)
        self.assertGreaterEqual(self.service.metadata_progress(self.alice)['paused'], 2)
        self.assertGreaterEqual(self.service.resume_metadata(self.alice), 2)

    def test_manual_and_automation_concurrency_are_bounded_and_saved(self):
        group_id = self.service.save_endpoint_group(
            self.alice, 'three-endpoints', 'test', '',
            [f'http://localhost:{port}/v1' for port in (8000, 8001, 8002)])
        self.assertEqual(self.service.available_llm_concurrency(self.alice, group_id), 3)
        self.service.save_scan_options(self.alice, True, group_id, concurrency=2)
        self.service.save_metadata_options(self.alice, group_id, False, 'missing', concurrency=1)
        settings = self.service.settings(self.alice)
        self.assertEqual((settings['scan_llm_concurrency'], settings['metadata_llm_concurrency']), (2, 1))
        with self.assertRaisesRegex(ValueError, '不能超过可用最大并发数 3'):
            self.service.save_scan_options(self.alice, True, group_id, concurrency=4)
        with self.assertRaisesRegex(ValueError, '不能超过可用最大并发数 3'):
            self.service.save_metadata_options(self.alice, group_id, False, 'full', concurrency=4)
        with self.assertRaisesRegex(ValueError, '非负整数'):
            self.service.save_metadata_options(self.alice, group_id, False, 'full', concurrency=1.5)
        self.service.save_automation(self.alice, enabled=False, interval_seconds=300,
                                     scan_use_llm=True, scan_llm_detect=False,
                                     scan_llm_group_id=group_id, scan_skip_existing=True,
                                     metadata_after_scan=True, metadata_mode='missing',
                                     metadata_llm_group_id=group_id,
                                     scan_llm_concurrency=3, metadata_llm_concurrency=2)
        exported = json.loads(self.service.export_automation(self.alice))
        self.assertEqual((exported['scan_llm_concurrency'], exported['metadata_llm_concurrency']), (3, 2))
        with self.assertRaisesRegex(ValueError, '不能超过可用最大并发数 3'):
            self.service.save_automation(self.alice, enabled=False, interval_seconds=300,
                                         scan_use_llm=True, scan_llm_detect=False,
                                         scan_llm_group_id=group_id, scan_skip_existing=True,
                                         metadata_after_scan=False, metadata_mode='missing',
                                         metadata_llm_group_id=group_id,
                                         scan_llm_concurrency=4)
        self.service.import_automation(self.alice, json.dumps(exported).encode())
        self.assertEqual(self.service.automation(self.alice)['metadata_llm_concurrency'], 2)
        capped = PlatformService(Database(self.config.database),
                                 replace(self.config, max_llm_concurrency=2))
        self.assertEqual(capped.available_llm_concurrency(self.alice, group_id), 2)

    def test_metadata_batch_uses_its_saved_concurrency_limit(self):
        self.service.scan(self.alice)
        group_id = self.service.save_endpoint_group(
            self.alice, 'three-endpoints', 'test', '',
            [f'http://localhost:{port}/v1' for port in (8000, 8001, 8002)])
        self.service.save_metadata_options(self.alice, group_id, False, 'missing', concurrency=1)
        self.assertGreaterEqual(self.service.enqueue_metadata(self.alice), 3)
        rows = self.service.db.all('SELECT llm_group_id,llm_concurrency FROM metadata_jobs WHERE user_id=?',
                                   (self.alice,))
        self.assertTrue(all(row['llm_group_id'] == group_id and row['llm_concurrency'] == 1
                            for row in rows))
        entered = threading.Event()
        release = threading.Event()

        def complete(*args, **kwargs):
            entered.set()
            release.wait(timeout=5)
            return '{}', 'test'

        with patch('app.metadata.group_completion', side_effect=complete):
            try:
                self.assertEqual(self.service.dispatch_metadata_jobs(), 1)
                self.assertTrue(entered.wait(timeout=5))
                self.assertEqual(self.service.dispatch_metadata_jobs(), 0)
            finally:
                release.set()
                wait(list(self.service._metadata_active), timeout=8)

    def test_metadata_recovery_preserves_pause_and_termination(self):
        self.service.scan(self.alice)
        group_id = self.service.save_endpoint_group(
            self.alice, 'recovery', 'test', '', ['http://localhost:8000/v1'])
        self.service.save_metadata_options(self.alice, group_id, False, 'missing')
        self.assertGreaterEqual(self.service.enqueue_metadata(self.alice), 3)
        with self.service.db.connect() as conn:
            ids = [row['id'] for row in conn.execute(
                "SELECT id FROM metadata_jobs WHERE user_id=? ORDER BY id LIMIT 3", (self.alice,))]
            for job_id, action in zip(ids, (None, 'pause', 'terminate')):
                conn.execute('UPDATE metadata_jobs SET status=?,stop_action=? WHERE id=?',
                             ('running', action, job_id))
        self.assertEqual(self.service.recover_interrupted_metadata_jobs(), 1)
        statuses = [self.service.db.one('SELECT status FROM metadata_jobs WHERE id=?',
                                        (job_id,))['status'] for job_id in ids]
        self.assertEqual(statuses, ['pending', 'paused', 'terminated'])

    def test_metadata_pause_resume_and_terminate(self):
        self.service.scan(self.alice)
        group_id = self.service.save_endpoint_group(self.alice, 'metadata', 'test', '',
                                                    ['http://localhost:8000/v1'])
        self.service.save_metadata_options(self.alice, group_id, False, 'missing')
        count = self.service.enqueue_metadata(self.alice)
        self.assertGreater(count, 1)

        def request_then_pause(*args, **kwargs):
            report = self.service.pause_metadata(self.alice)
            self.assertEqual(report['queued_paused'], count - 1)
            self.assertEqual(report['running_pause_requested'], 1)
            return '{}', 'test'

        with patch('app.metadata.group_completion', side_effect=request_then_pause):
            self.service.process_one_metadata_job()
        progress = self.service.metadata_progress(self.alice)
        self.assertEqual(progress['paused'], count)
        self.assertEqual(progress['active'], 0)
        self.assertTrue(progress['paused_control'])
        with patch('app.metadata.group_completion', side_effect=AssertionError('paused work must not run')):
            self.service.process_one_metadata_job()
        self.assertEqual(self.service.db.one('SELECT COUNT(*) AS n FROM metadata_runs WHERE user_id=?',
                                             (self.alice,))['n'], 0)
        self.assertEqual(self.service.pause_metadata(self.bob),
                         {'queued_paused': 0, 'running_pause_requested': 0})
        batch_id = progress['batch_id']
        self.assertEqual(progress['resumable'], count)
        self.assertEqual(self.service.resume_metadata(self.alice), count)
        resumed = self.service.metadata_progress(self.alice)
        self.assertEqual(resumed['batch_id'], batch_id)
        self.assertEqual(resumed['pending'], count)
        self.assertEqual(resumed['resumable'], 0)
        self.assertFalse(resumed['paused_control'])
        self.assertEqual(self.service.resume_metadata(self.bob), 0)
        terminated = self.service.terminate_metadata(self.alice)
        self.assertEqual(terminated['queued_terminated'], count)
        self.assertEqual(self.service.metadata_progress(self.alice)['terminated'], count)
        self.assertEqual(self.service.metadata_progress(self.alice)['resumable'], 0)

    def test_terminating_inflight_metadata_discards_result(self):
        self.service.scan(self.alice)
        group_id = self.service.save_endpoint_group(self.alice, 'metadata', 'test', '',
                                                    ['http://localhost:8000/v1'])
        self.service.save_metadata_options(self.alice, group_id, False, 'missing')
        dataset_id = self.service.datasets(self.alice)[0]['id']
        self.service.enqueue_metadata(self.alice, dataset_ids=[dataset_id])

        def request_then_terminate(*args, **kwargs):
            report = self.service.terminate_metadata(self.alice)
            self.assertEqual(report['running_stop_requested'], 1)
            return '{}', 'test'

        with patch('app.metadata.group_completion', side_effect=request_then_terminate):
            self.service.process_one_metadata_job()
        progress = self.service.metadata_progress(self.alice)
        self.assertEqual(progress['terminated'], 1)
        self.assertEqual(progress['resumable'], 0)
        self.assertEqual(self.service.db.one('SELECT COUNT(*) AS n FROM metadata_runs WHERE user_id=?',
                                             (self.alice,))['n'], 0)

    def test_llm_name_survives_followup_scan(self):
        self.service.scan(self.alice)
        first = self.service.datasets(self.alice)[0]
        group_id = self.service.save_endpoint_group(self.alice, 'names', 'test-model', '',
                                                    ['http://localhost:8000/v1'])
        with patch('app.services.group_completion', return_value=(
                json.dumps([{'id': first['id'], 'name': '优化后的数据集名称'}], ensure_ascii=False), 'test-model')):
            self.service.optimize_dataset_names(self.alice, group_id)
        self.assertEqual(self.service.dataset(self.alice, first['id'])['name'], '优化后的数据集名称')
        self.service.scan(self.alice)
        self.assertEqual(self.service.dataset(self.alice, first['id'])['name'], '优化后的数据集名称')

    def test_skip_existing_and_overwrite(self):
        self.service.scan(self.alice)
        item = self.service.datasets(self.alice)[0]
        with self.service.db.connect() as conn:
            conn.execute("UPDATE datasets SET name='手工名称',direct_bytes=12345 WHERE id=?", (item['id'],))
        self.service.scan(self.alice)
        unchanged = self.service.dataset(self.alice, item['id'])
        self.assertEqual(unchanged['name'], '手工名称')
        self.assertEqual(unchanged['direct_bytes'], 12345)
        self.service.scan(self.alice, skip_existing=False)
        refreshed = self.service.dataset(self.alice, item['id'])
        self.assertNotEqual(refreshed['name'], '手工名称')
        self.assertNotEqual(refreshed['direct_bytes'], 12345)
        self.assertEqual(refreshed['path'], item['path'])

    def test_invalid_dataset_move_or_delete(self):
        self.service.scan(self.alice)
        item = next(row for row in self.service.datasets(self.alice)
                    if row['path'] == str((self.root / 'excluded').resolve()))
        group_id = self.service.create_group(self.alice, 'Keep')
        self.service.add_group_item(self.alice, group_id, item['path'], 'dataset')
        target = self.root / 'replacement'
        (self.root / 'excluded').rename(target)
        self.assertIn(item['id'], {row['id'] for row in self.service.invalid_datasets(self.alice)})
        report = self.service.resolve_invalid_datasets(self.alice, {item['id']: str(target)})
        self.assertEqual(report, {'moved': 1, 'deleted': 0})
        self.assertEqual(self.service.dataset(self.alice, item['id'])['path'], str(target.resolve()))
        self.assertEqual(self.service.groups(self.alice)[0]['items'][0]['path'], str(target.resolve()))
        target.rename(self.root / 'removed')
        report = self.service.resolve_invalid_datasets(self.alice, {item['id']: ''})
        self.assertEqual(report, {'moved': 0, 'deleted': 1})
        with self.assertRaisesRegex(ValueError, '不存在'):
            self.service.dataset(self.alice, item['id'])

    def test_groups_and_favorites_are_private(self):
        self.service.scan(self.alice)
        item = self.service.datasets(self.alice)[0]
        group_id = self.service.create_group(self.alice, 'Review')
        self.service.add_group_item(self.alice, group_id, item['path'], 'dataset')
        self.assertEqual(len(self.service.groups(self.alice)[0]['items']), 1)
        self.assertEqual(self.service.groups(self.bob), [])
        self.assertTrue(self.service.toggle_favorite(self.alice, item['id']))
        self.assertTrue(self.service.is_favorite(self.alice, item['id']))
        self.assertFalse(self.service.is_favorite(self.bob, item['id']))

    def test_sampling_is_bounded(self):
        rows, scope = sample_file(self.root / 'corpus' / 'data' / 'train' / 'part.jsonl', limit=5)
        self.assertEqual(len(rows), 5)
        self.assertIn('抽样', scope)

    def test_json_lines_inside_json_and_compressed(self):
        import zstandard
        path = self.root / 'corpus' / 'mixed.json'
        path.write_text('{"text":"a"}\n{"text":"b"}\n', encoding='utf-8')
        rows, _ = sample_file(path, limit=5)
        self.assertEqual(len(rows), 2)
        compressed = self.root / 'corpus' / 'part.jsonl.zsd'
        compressed.write_bytes(zstandard.ZstdCompressor().compress(path.read_bytes()))
        rows, _ = sample_file(compressed, limit=5)
        self.assertEqual(len(rows), 2)

    def test_parquet_sample(self):
        import pyarrow as pa
        import pyarrow.parquet as pq
        path = self.root / 'corpus' / 'part.parquet'
        pq.write_table(pa.table({'text': ['a', 'b', 'c'], 'score': [1, 2, 3]}), path, row_group_size=2)
        rows, scope = sample_file(path, limit=2)
        self.assertEqual(len(rows), 2)
        self.assertIn('Row Group', scope)

    def test_content_form_tags_are_multi_select_and_attached_to_dataset(self):
        self.service.scan(self.alice)
        item = next(row for row in self.service.datasets(self.alice) if row['name'] == 'corpus')
        group_id = self.service.save_endpoint_group(self.alice, 'metadata', 'test-model', '',
                                                    ['http://localhost:8000/v1'])
        self.service.save_metadata_options(self.alice, group_id, False, 'missing')
        response = json.dumps({'description': '测试语料', 'tags': {
            'content_form': ['自然语言正文', '问答', 'HTML', '问答', '未定义形态'],
            'training_stage': ['SFT'],
        }, 'tag_details': {
            'content_form': [
                {'value': value, 'confidence': 0.8, 'sources': ['Sample'],
                 'evidence': ['样本体现该内容形态'], 'inherited': False}
                for value in ['自然语言正文', '问答', 'HTML']
            ],
            'training_stage': [{'value': 'SFT', 'confidence': 0.7,
                                'sources': ['README'], 'evidence': ['README 描述了微调'],
                                'inherited': False}],
        }}, ensure_ascii=False)
        with patch('app.metadata.group_completion', return_value=(response, 'test-model')) as completion:
            enrich_dataset(self.service.db, self.config, self.alice, item['id'])
        prompt = next(call.args[-1][1]['content'] for call in completion.call_args_list
                      if '标签体系：' in call.args[-1][1]['content'])
        self.assertIn('content_form', prompt)
        self.assertIn('数学公式', prompt)
        saved = json.loads(self.service.dataset(self.alice, item['id'])['tags_json'])
        self.assertEqual(saved['content_form'], ['自然语言正文', '问答', 'html'])
        self.assertEqual(saved['training_stage'], ['监督微调'])
        self.assertIn('JSONL', saved['file_format'])
        detail = json.loads(self.service.dataset(self.alice, item['id'])['metadata_details_json'])
        self.assertEqual(len(detail['tag_details']['content_form']), 3)
        run = self.service.db.one('SELECT * FROM metadata_runs WHERE dataset_id=?', (item['id'],))
        self.assertEqual(run['schema_version'], '1.1')
        self.assertEqual(len(run['metadata_input_hash']), 64)
        with patch('app.metadata.group_completion', return_value=(response, 'test-model')):
            enrich_dataset(self.service.db, self.config, self.alice, item['id'],
                           force=True, keep_snapshot=True)
        self.assertEqual(self.service.db.one('SELECT COUNT(*) AS n FROM metadata_runs '
                                             'WHERE user_id=? AND dataset_id=?',
                                             (self.alice, item['id']))['n'], 2)
        self.assertEqual(self.service.db.one('SELECT COUNT(*) AS n FROM metadata_snapshots '
                                             'WHERE user_id=? AND dataset_id=?',
                                             (self.alice, item['id']))['n'], 1)
        self.assertEqual(self.service.dataset(self.bob, item['id'])['id'], item['id'])

    def test_long_metadata_evidence_is_split_into_bounded_requests(self):
        readme = self.root / 'corpus' / 'README.md'
        readme.write_text('这是用于训练的数据说明，包含样本结构与清洗步骤。' * 800, encoding='utf-8')
        original = readme.read_bytes()
        self.service.scan(self.alice)
        item = next(row for row in self.service.datasets(self.alice) if row['name'] == 'corpus')
        group_id = self.service.save_endpoint_group(self.alice, 'metadata', 'test-model', '',
                                                    ['http://localhost:8000/v1'])
        self.service.save_metadata_options(self.alice, group_id, False, 'missing')
        calls = []

        def complete(db, config, user_id, selected_group, messages, **kwargs):
            calls.append(messages)
            self.assertLessEqual(_estimated_tokens(''.join(part['content'] for part in messages)),
                                 METADATA_INPUT_TOKEN_BUDGET)
            if '证据整理器' in messages[0]['content'] or '合并数据集证据摘要' in messages[0]['content']:
                return 'README 声明有训练数据；样本显示文本字段，质量仍待复核。', 'test-model'
            return json.dumps({'description': '训练数据介绍', 'tags': {}, 'tag_details': {}},
                              ensure_ascii=False), 'test-model'

        with patch('app.metadata.group_completion', side_effect=complete):
            enrich_dataset(self.service.db, self.config, self.alice, item['id'])
        self.assertGreater(len(calls), 2)
        self.assertTrue(any('evidence_summary' in call[1]['content'] for call in calls))
        self.assertIn('"examples"', calls[-1][1]['content'])
        snapshot = self.service.db.one('SELECT input_snapshot_json FROM metadata_runs WHERE dataset_id=?',
                                       (item['id'],))
        self.assertGreater(len(json.loads(snapshot['input_snapshot_json'])['evidence_batches']), 1)
        self.assertEqual(readme.read_bytes(), original)

    def test_short_readme_uses_public_clue_and_local_examples_for_detailed_introduction(self):
        self.service.scan(self.alice)
        item = next(row for row in self.service.datasets(self.alice) if row['name'] == 'corpus')
        group_id = self.service.save_endpoint_group(self.alice, 'metadata', 'test-model', '',
                                                    ['http://localhost:8000/v1'])
        self.service.save_metadata_options(self.alice, group_id, False, 'missing')
        readme = self.root / 'corpus' / 'README.md'
        sample = self.root / 'corpus' / 'data' / 'train' / 'part.jsonl'
        before = (readme.read_bytes(), sample.read_bytes())
        calls = []
        detailed = ('## 数据概况\n观察到 JSONL 文本记录。\n## 可能来源与证据\n'
                    '公开资料仅是名称相似线索，来源待核实。\n## 样例观察\n'
                    '局部样例为 example 1，不代表全量。\n## 训练使用场景\n'
                    '继续预训练可能需要正文清洗；SFT 需要问答映射。\n## 可能问题\n'
                    '重复、污染、隐私与许可待核实。\n## 优化建议\n'
                    '先去重与过滤，再划分训练和验证集，并人工抽样复核。'
                    '对采样记录检查空值、乱码和异常长度，并按数据来源记录每一步处理版本。'
                    '训练前另需确认版权授权范围，建立可复现的质量评估和泄漏检测流程。'
                    '预训练需检查文本覆盖与模板噪声，SFT 需核实指令、输入和回答字段，'
                    '偏好优化须有成对偏好证据，评测则需要独立划分并排查训练集污染。')

        def complete(db, config, user_id, selected_group, messages, **kwargs):
            calls.append(messages)
            if '详细智能介绍' in messages[0]['content']:
                return detailed, 'test-model'
            return json.dumps({'description': '简短介绍', 'tags': {}, 'tag_details': {}},
                              ensure_ascii=False), 'test-model'

        sources = [{'title': 'Public card', 'url': 'https://huggingface.co/datasets/org/corpus',
                    'snippet': 'Potential public source', 'identity_status': '名称相似，待核实'}]
        with patch('app.metadata.search_public_sources', return_value=sources) as search:
            with patch('app.metadata.group_completion', side_effect=complete):
                result = enrich_dataset(self.service.db, self.config, self.alice, item['id'])
        self.assertEqual(search.call_args.args[2], 'corpus')
        self.assertEqual(result['description'], detailed)
        self.assertIn('example', calls[-1][1]['content'])
        self.assertIn('名称相似，待核实', calls[-1][1]['content'])
        self.assertEqual((readme.read_bytes(), sample.read_bytes()), before)
        run = self.service.db.one('SELECT input_snapshot_json FROM metadata_runs WHERE dataset_id=?',
                                  (item['id'],))
        self.assertEqual(json.loads(run['input_snapshot_json'])['introduction_response'], detailed)

    def test_metadata_retries_smaller_final_prompt_after_context_error(self):
        self.service.scan(self.alice)
        item = next(row for row in self.service.datasets(self.alice) if row['name'] == 'corpus')
        group_id = self.service.save_endpoint_group(self.alice, 'metadata', 'test-model', '',
                                                    ['http://localhost:8000/v1'])
        self.service.save_metadata_options(self.alice, group_id, False, 'missing')
        calls = []

        def complete(db, config, user_id, selected_group, messages, **kwargs):
            calls.append(messages)
            if len(calls) == 1:
                raise RuntimeError('Endpoint HTTP 400: maximum context length is 8192 input_tokens')
            return json.dumps({'description': '缩短后成功', 'tags': {}, 'tag_details': {}},
                              ensure_ascii=False), 'test-model'

        with patch('app.metadata.group_completion', side_effect=complete):
            enrich_dataset(self.service.db, self.config, self.alice, item['id'])
        self.assertEqual(len(calls), 3)
        self.assertLessEqual(_estimated_tokens(''.join(part['content'] for part in calls[1])), 2800)
        run = self.service.db.one('SELECT user_prompt FROM metadata_runs WHERE dataset_id=?', (item['id'],))
        self.assertEqual(run['user_prompt'], calls[1][1]['content'])

    def test_inheritance_requires_parent_tag_and_allowed_dimension(self):
        self.service.scan(self.alice)
        parent = next(item for item in self.service.datasets(self.alice) if item['name'] == 'corpus')
        child = next(item for item in self.service.datasets(self.alice)
                     if item['parent_id'] == parent['id'])
        with self.service.db.connect() as conn:
            conn.execute('UPDATE datasets SET description=?,tags_json=? WHERE id=?',
                         ('父数据集', json.dumps({'source_organization': ['ExampleOrg'],
                                              'language': ['中文']}), parent['id']))
        group_id = self.service.save_endpoint_group(self.alice, 'metadata', 'test-model', '',
                                                    ['http://localhost:8000/v1'])
        self.service.save_metadata_options(self.alice, group_id, False, 'missing')
        response = json.dumps({'description': '子数据集', 'tags': {
            'source_organization': ['ExampleOrg'], 'language': ['中文'],
            'dataset_series': ['Invented'],
        }, 'tag_details': {
            'source_organization': [{'value': 'ExampleOrg', 'confidence': 0.8,
                                     'sources': ['parent'], 'evidence': ['父级标签'],
                                     'inherited': True, 'inherited_from': parent['path']}],
            'language': [{'value': '中文', 'confidence': 0.8, 'sources': ['parent'],
                          'evidence': ['父级标签'], 'inherited': True,
                          'inherited_from': parent['path']}],
            'dataset_series': [{'value': 'Invented', 'confidence': 0.8,
                                'sources': ['parent'], 'evidence': ['父级标签'],
                                'inherited': True, 'inherited_from': parent['path']}],
        }}, ensure_ascii=False)
        with patch('app.metadata.group_completion', return_value=(response, 'test-model')):
            enrich_dataset(self.service.db, self.config, self.alice, child['id'])
        saved = json.loads(self.service.dataset(self.alice, child['id'])['tags_json'])
        self.assertEqual(saved['source_organization'], ['ExampleOrg'])
        self.assertEqual(saved['language'], [])
        self.assertEqual(saved['dataset_series'], [])

    def test_large_text_summary_is_bounded(self):
        result = summarize({'text': 'x' * 100_000})
        self.assertEqual(result['text']['length'], 100_000)
        self.assertTrue(result['text']['truncated'])

    def test_facets_follow_search_and_level_then_apply_multiple_dimensions(self):
        items = [
            {'name': 'Corpus', 'path': '/data/corpus', 'level': 1,
             'tags_json': json.dumps({'domain': ['教育'], 'content_form': ['自然语言正文', '问答']})},
            {'name': 'Corpus child', 'path': '/data/corpus/child', 'level': 2,
             'tags_json': json.dumps({'domain': ['教育', '科技'], 'content_form': ['代码']})},
            {'name': 'Other', 'path': '/data/other', 'level': 1,
             'tags_json': json.dumps({'domain': ['科技'], 'content_form': ['代码']})},
        ]
        count, facets = facet_counts(items, 'corpus', 1)
        self.assertEqual(count, 1)
        self.assertEqual(facets['domain']['教育'], 1)
        self.assertEqual(facet_dimension_counts(items, 'corpus', 1),
                         {'domain': 1, 'content_form': 1})
        self.assertEqual(facet_dimension_counts(items, 'corpus', 'all'),
                         {'domain': 2, 'content_form': 2})
        self.assertTrue(level_hit({'level': 1}, 3))
        self.assertTrue(level_hit({'level': 3}, 3))
        self.assertFalse(level_hit({'level': 4}, 3))
        self.assertEqual(facet_counts(items, 'corpus', 2)[0], 2)
        self.assertTrue(dataset_hit(items[1], 'corpus', 2,
                                    {'domain': {'教育', '科技'}, 'content_form': {'代码'}}))
        self.assertFalse(dataset_hit(items[0], 'corpus', 1,
                                     {'domain': {'教育'}, 'content_form': {'代码'}}))

    def test_jsonl_preview_formatting(self):
        result = format_text_preview('{"a":1}\n{"b":2}\n', 'part.jsonl')
        self.assertIn('"a": 1', result)
        self.assertIn('"b": 2', result)

    def test_automation_is_opt_in_and_import_export_is_private(self):
        self.assertFalse(self.service.automation(self.alice)['enabled'])
        group_id = self.service.save_endpoint_group(self.alice, 'auto', 'test-model', '',
                                                    ['http://localhost:8000/v1'])
        self.service.save_automation(self.alice, enabled=True, interval_seconds=600,
                                     scan_use_llm=True, scan_llm_detect=True,
                                     scan_llm_group_id=group_id, scan_skip_existing=True,
                                     metadata_after_scan=True, metadata_mode='missing',
                                     metadata_llm_group_id=group_id)
        exported = self.service.export_automation(self.alice)
        self.assertNotIn(b'test-model', exported)
        with self.assertRaises(ValueError):
            self.service.import_automation(self.bob, exported)
        self.service.save_endpoint_group(self.bob, 'auto', 'test-model', '',
                                         ['http://localhost:8001/v1'])
        self.service.import_automation(self.bob, exported)
        self.assertTrue(self.service.automation(self.bob)['enabled'])

    def test_metadata_batch_progress_and_import_export(self):
        self.service.scan(self.alice)
        group_id = self.service.save_endpoint_group(self.alice, 'metadata', 'test-model', '',
                                                    ['http://localhost:8000/v1'])
        self.service.save_metadata_options(self.alice, group_id, False, 'missing')
        count = self.service.enqueue_metadata(self.alice)
        progress = self.service.metadata_progress(self.alice)
        self.assertEqual(progress['total'], count)
        self.assertEqual(progress['pending'], count)
        self.assertEqual(self.service.metadata_progress(self.bob)['total'], 0)
        exported = self.service.export_metadata(self.alice)
        self.assertEqual(self.service.import_metadata(self.bob, exported)['imported'],
                         len(self.service.datasets(self.bob)))
        report = self.service.import_metadata(self.alice, exported)
        self.assertEqual(report['imported'], len(self.service.datasets(self.alice)))

    def test_llm_screening_exempts_explicit_whitelist(self):
        corpus = str((self.root / 'corpus').resolve())
        self.service.add_rule(self.alice, corpus, 'allow')
        group_id = self.service.save_endpoint_group(self.alice, 'scan', 'test-model', '',
                                                    ['http://localhost:8000/v1'])
        reviewed = []

        def reject_candidates(db, config, user_id, requested_group, messages, **kwargs):
            payload = json.loads(messages[1]['content'])
            reviewed.extend(item['path'] for item in payload)
            return json.dumps({'decisions': [
                {'path': item['path'], 'verdict': 'reject', 'confidence': 0.99,
                 'reason': '测试用明确排除'} for item in payload
            ]}), 'test-model'

        with patch('app.scan_assist.group_completion', side_effect=reject_candidates):
            self.service.scan(self.alice, group_id=group_id, detect_llm=True)
        self.assertNotIn(corpus, reviewed)
        self.assertIn(corpus, {item['path'] for item in self.service.datasets(self.alice)})
        self.assertEqual(self.service.scan_status(self.alice)['phase'], 'done')
        self.assertGreater(self.service.scan_status(self.alice)['directories'], 0)

    def test_dataset_chat_uses_private_catalog_and_current_dataset_samples(self):
        self.service.scan(self.alice)
        current = next(item for item in self.service.datasets(self.alice) if item['name'] == 'corpus')
        group_id = self.service.save_endpoint_group(self.alice, 'chat', 'test-model', '',
                                                    ['http://localhost:8000/v1'])
        captured = []

        def answer(db, config, user_id, requested_group, messages, **kwargs):
            captured.extend(messages)
            return '适合，但需要继续检查许可证。', 'test-model'

        with patch('app.dataset_chat.group_completion', side_effect=answer):
            result = self.service.chat_about_datasets(
                self.alice, group_id, '适合 SFT 吗？',
                [{'role': 'system', 'content': '不应进入历史'},
                 {'role': 'user', 'content': '先看任务匹配'},
                 {'role': 'assistant', 'content': '好的'}],
                current['id'])
        self.assertIn('许可证', result)
        context = json.loads(captured[1]['content'].split('\n', 1)[1])
        self.assertEqual(context['current_dataset']['id'], current['id'])
        self.assertTrue(context['current_dataset']['samples'])
        self.assertEqual(context['catalog_count'], len(self.service.datasets(self.alice)))
        self.assertNotIn('不应进入历史', json.dumps(captured, ensure_ascii=False))
        self.assertEqual(captured[-1], {'role': 'user', 'content': '适合 SFT 吗？'})

        with self.assertRaisesRegex(ValueError, 'Endpoint Group 不存在'):
            self.service.chat_about_datasets(self.bob, group_id, '列出数据集', [])
        with self.service.db.connect() as conn:
            conn.execute('DELETE FROM user_root_permissions WHERE user_id=?', (self.bob,))
        with self.assertRaisesRegex(ValueError, '无权访问'):
            self.service.chat_about_datasets(self.bob, self.service.save_endpoint_group(
                self.bob, 'chat', 'test-model', '', ['http://localhost:8001/v1']),
                '评价当前数据集', [], current['id'])


if __name__ == '__main__':
    unittest.main()
