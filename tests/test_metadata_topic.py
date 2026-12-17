from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace

from app.metadata_schema import load_metadata_spec, normalize_tags, normalize_value, schema_text


class MetadataTopicTests(unittest.TestCase):
    def setUp(self):
        project = Path(__file__).resolve().parents[1]
        self.schema, self.prompts = load_metadata_spec(SimpleNamespace(project_dir=project))

    def test_topic_is_bounded_enum_with_canonical_aliases(self):
        topic = self.schema['dimensions']['topic']
        self.assertEqual(topic['type'], 'enum')
        self.assertEqual(topic['max_values'], 5)
        self.assertIn('人工智能', topic['values'])
        self.assertIn('新能源汽车', topic['values'])
        self.assertEqual(normalize_value(self.schema, 'topic', '市场研究'), '市场调研')
        self.assertEqual(normalize_value(self.schema, 'topic', '新能源汽'), '新能源汽车')
        self.assertEqual(normalize_value(self.schema, 'topic', '消费者权'), '消费者权益')
        self.assertIsNone(normalize_value(self.schema, 'topic', '模型自造主题'))

    def test_topic_deduplicates_aliases_and_limits_count(self):
        tags = normalize_tags(self.schema, {'topic': [
            '市场研究', '市场调研', '人工智能', '网络安全', '宏观经济',
            '物联网0.1', '云计算', '模型自造主题']}, [])
        self.assertEqual(tags['topic'], [
            '市场调研', '人工智能', '网络安全', '宏观经济', '物联网'])
        self.assertIn('"type":"enum"', schema_text(self.schema))

    def test_prompt_distinguishes_topic_and_discourages_guessing(self):
        system = self.prompts['metadata_identification']['system']
        self.assertIn('“主题”是更具体的内容议题', system)
        self.assertIn('topic 返回空数组', system)
        self.assertIn('不要同时输出同义标签', system)


if __name__ == '__main__':
    unittest.main()
