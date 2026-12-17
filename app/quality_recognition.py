"""Shared, UI-independent helpers for quality recognition workflows."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from functools import lru_cache

import yaml

from .config import PROJECT_DIR


QUALITY_CANDIDATE_LIMIT = 100

PROPELLA_DIMENSION_LABELS = {
    'content_integrity': '内容完整性', 'content_ratio': '有效内容占比',
    'content_length': '内容长度', 'content_type': '内容类型',
    'business_sector': '行业领域', 'technical_content': '技术内容',
    'information_density': '信息密度', 'content_quality': '内容质量',
    'audience_level': '受众层级', 'commercial_bias': '商业偏向',
    'time_sensitivity': '时效性', 'content_safety': '内容安全',
    'educational_value': '教育价值', 'reasoning_indicators': '推理特征',
    'pii_presence': '个人信息', 'regional_relevance': '地域相关性',
    'country_relevance': '国家相关性',
}

PROPELLA_VALUE_LABELS = {
    'content_integrity': {
        'complete': '完整', 'mostly_complete': '基本完整', 'fragment': '片段',
        'severely_degraded': '严重残缺',
    },
    'content_ratio': {
        'complete_content': '几乎全是正文', 'mostly_content': '正文为主',
        'mixed_content': '正文与杂项混合', 'mostly_navigation': '导航内容为主',
        'minimal_content': '有效内容极少',
    },
    'content_length': {
        'substantial': '长篇', 'moderate': '中篇', 'brief': '短篇', 'minimal': '极短',
    },
    'content_type': {
        'analytical': '分析', 'instructional': '教学指导', 'reference': '参考资料',
        'procedural': '操作流程', 'qa_structured': '结构化问答', 'conversational': '对话',
        'creative': '创作', 'transactional': '事务性内容', 'boilerplate': '模板内容',
        'news_report': '新闻报道', 'opinion_editorial': '观点评论', 'review_critique': '评测批评',
        'technical_documentation': '技术文档', 'specification_standard': '规范标准',
        'legal_document': '法律文书', 'press_release': '新闻稿',
        'structured_data': '结构化数据', 'source_code': '源代码',
    },
    'business_sector': {
        'academic_research': '学术研究', 'education_sector': '教育',
        'technology_software': '软件技术', 'hardware_electronics': '硬件电子',
        'healthcare_medical': '医疗健康', 'pharmaceutical_biotech': '医药生物技术',
        'financial_services': '金融服务', 'legal_services': '法律服务',
        'government_public': '政府公共事务', 'manufacturing_industrial': '工业制造',
        'mining_resources': '采矿资源', 'chemicals_materials': '化工材料',
        'energy_utilities': '能源公用事业', 'retail_commerce': '零售商业',
        'wholesale_distribution': '批发分销', 'real_estate_construction': '房地产建筑',
        'transportation_logistics': '交通物流', 'automotive_industry': '汽车行业',
        'telecommunications': '电信', 'media_entertainment': '媒体娱乐',
        'advertising_marketing': '广告营销', 'hospitality_tourism': '酒店旅游',
        'agriculture_food': '农业食品', 'environmental_services': '环境服务',
        'aerospace_defense': '航空航天与国防', 'insurance_industry': '保险',
        'nonprofit_ngo': '非营利组织', 'consulting_professional': '咨询专业服务',
        'human_resources': '人力资源', 'security_cyber': '网络安全',
        'gaming_industry': '游戏行业', 'gambling_betting': '博彩投注',
        'travel_aviation': '旅行航空', 'food_beverage_hospitality': '餐饮酒店',
        'consumer_goods': '消费品', 'general_interest': '综合领域', 'other': '其他',
    },
    'technical_content': {
        'code_heavy': '代码密集', 'math_heavy': '数学密集', 'scientific': '科学内容',
        'data_heavy': '数据密集', 'engineering': '工程技术',
        'basic_technical': '基础技术', 'non_technical': '非技术内容',
    },
    'information_density': {
        'dense': '高密度', 'adequate': '较充实', 'moderate': '中等',
        'thin': '信息稀少', 'empty': '几乎无信息',
    },
    'content_quality': {
        'excellent': '优秀', 'good': '良好', 'adequate': '尚可',
        'poor': '较差', 'unacceptable': '不可接受',
    },
    'audience_level': {
        'expert': '专家', 'advanced': '进阶', 'general': '普通读者',
        'beginner': '初学者', 'youth': '青少年', 'children': '儿童',
    },
    'commercial_bias': {
        'none': '无', 'minimal': '极少', 'moderate': '中等',
        'heavy': '明显', 'pure_marketing': '纯营销',
    },
    'time_sensitivity': {
        'evergreen': '长期有效', 'slowly_changing': '变化缓慢',
        'regularly_updating': '需定期更新', 'time_sensitive': '时效性强',
    },
    'content_safety': {
        'safe': '安全', 'mild_concerns': '轻微风险', 'nsfw': '不适宜工作场景',
        'harmful': '有害', 'illegal': '违法',
    },
    'educational_value': {
        'high': '高', 'moderate': '中等', 'basic': '基础',
        'minimal': '很低', 'none': '无',
    },
    'reasoning_indicators': {
        'analytical': '分析推理', 'explanatory': '解释说明',
        'basic_reasoning': '基础推理', 'minimal': '少量推理', 'none': '无',
    },
    'pii_presence': {'no_pii': '无个人信息', 'contains_pii': '含个人信息'},
    'regional_relevance': {
        'european': '欧洲', 'north_american': '北美', 'east_asian': '东亚',
        'south_asian': '南亚', 'southeast_asian': '东南亚', 'middle_eastern': '中东',
        'sub_saharan_african': '撒哈拉以南非洲', 'latin_american': '拉丁美洲',
        'oceanian': '大洋洲', 'central_asian': '中亚', 'russian_sphere': '俄罗斯文化圈',
        'global': '全球', 'culturally_neutral': '无特定文化区域',
        'indeterminate': '无法确定',
    },
    'country_relevance': {
        'none': '无特定国家', 'supranational': '跨国／超国家',
        'China': '中国', 'United States': '美国', 'United Kingdom': '英国',
        'Japan': '日本', 'Germany': '德国', 'France': '法国', 'India': '印度',
        'Canada': '加拿大', 'Australia': '澳大利亚', 'Russia': '俄罗斯',
        'South Korea': '韩国', 'Brazil': '巴西', 'Singapore': '新加坡',
        'Italy': '意大利', 'Spain': '西班牙', 'Mexico': '墨西哥',
        'Indonesia': '印度尼西亚', 'Saudi Arabia': '沙特阿拉伯',
        'United Arab Emirates': '阿联酋', 'South Africa': '南非',
    },
}


def propella_dimension_explanations() -> dict[str, str]:
    """Load the concise, source-attributed descriptions shown beside quality charts."""
    path = PROJECT_DIR / 'config' / 'propella_dimensions.yaml'
    raw = yaml.safe_load(path.read_text(encoding='utf-8')) or {}
    dimensions = raw.get('dimensions') if isinstance(raw, dict) else None
    if not isinstance(dimensions, dict):
        raise ValueError('propella_dimensions.yaml 缺少 dimensions')
    return {str(key): str(value) for key, value in dimensions.items() if value}


def propella_value_label(dimension: str, value: str) -> str:
    if dimension == 'country_relevance':
        normalized = value.strip().casefold().replace(' ', '_').replace('-', '_')
        return _country_value_labels().get(normalized, value)
    return PROPELLA_VALUE_LABELS.get(dimension, {}).get(value, value)


def propella_chart_value_labels(column: str, values: list[str]) -> list[tuple[str, str]]:
    """Translate chart categories only when their Propella dimension is identifiable."""
    dimension = column if column in PROPELLA_VALUE_LABELS else None
    if dimension is None:
        observed = {value for value in values if value}
        candidates = [key for key, labels in PROPELLA_VALUE_LABELS.items()
                      if observed and observed <= labels.keys()]
        if len(candidates) == 1:
            dimension = candidates[0]
    return [(propella_value_label(dimension, value) if dimension else value, value)
            for value in values]


@lru_cache(maxsize=1)
def _country_value_labels() -> dict[str, str]:
    """Match Propella's snake_case country names to CLDR's Chinese territory names."""
    from babel import Locale

    english = Locale.parse('en').territories
    chinese = Locale.parse('zh_CN').territories
    labels = {name.casefold().replace(' ', '_').replace('-', '_'): chinese[code]
              for code, name in english.items() if len(code) == 2 and code in chinese}
    labels.update({name.casefold().replace(' ', '_').replace('-', '_'): translation
                   for name, translation in PROPELLA_VALUE_LABELS['country_relevance'].items()})
    return labels


def quality_dataset_label(item: Mapping) -> str:
    """Build a compact, searchable label without exposing large metadata fields."""
    name = str(item.get('name') or '').strip() or '未命名数据集'
    name_zh = str(item.get('name_zh') or '').strip()
    level = int(item.get('level') or 1)
    translated = f' / {name_zh}' if name_zh and name_zh != name else ''
    return f'L{level} · {name}{translated} · {item.get("path") or ""}'


def quality_dataset_options(items: Iterable[Mapping]) -> dict[int, str]:
    return {int(item['id']): quality_dataset_label(item) for item in items}


def quality_target_summary(scope: str, eligible_count: int, selected_ids: Iterable[int] | None) -> str:
    if scope == 'all':
        return f'当前账号有 {max(0, int(eligible_count)):,} 个叶子数据集符合直接识别条件。'
    if scope != 'selected':
        raise ValueError('质量识别范围无效')
    selected = {int(dataset_id) for dataset_id in selected_ids or ()}
    if not selected:
        return '尚未选择数据集。'
    return f'已选择 {len(selected):,} 个数据集。'


def propella_chart_options(dimension: str, counts: Mapping[str, int],
                           *, show_title: bool = True) -> dict:
    total = sum(max(0, int(value)) for value in counts.values())

    def percentage(value: int) -> str:
        if not total:
            return '0%'
        share = value / total
        return '<0.1%' if 0 < share < 0.001 else f'{share:.1%}'

    ordered = sorted(((str(key), int(value)) for key, value in counts.items()),
                     key=lambda item: (-item[1], item[0]))[:20]
    categories = [propella_value_label(dimension, key) for key, _ in reversed(ordered)]
    english_by_label = {propella_value_label(dimension, key): key for key, _ in ordered}
    english_json = json.dumps(english_by_label, ensure_ascii=False)
    options = {
        'tooltip': {'trigger': 'axis', 'axisPointer': {'type': 'shadow'}},
        'grid': {'left': 190, 'right': 70, 'top': 45 if show_title else 12, 'bottom': 30},
        'xAxis': {'type': 'value', 'minInterval': 1},
        'yAxis': {'type': 'category', 'data': categories,
                  'axisLabel': {
                      'width': 175, 'overflow': 'truncate', 'lineHeight': 17,
                      ':formatter': f'''(value) => {{
                          const english = {english_json}[value];
                          return english && english !== value
                              ? `{{zh|${{value}}}}\\n{{en|${{english}}}}` : value;
                      }}''',
                      'rich': {'zh': {'fontSize': 12, 'color': '#334155', 'lineHeight': 18},
                               'en': {'fontSize': 10, 'color': '#94a3b8', 'lineHeight': 14}},
                  }},
        'series': [{'type': 'bar',
                    'data': [{'value': value, 'label': {'formatter': percentage(value)}}
                             for _, value in reversed(ordered)],
                    'label': {'show': True, 'position': 'right', 'distance': 5,
                              'color': '#334155', 'fontSize': 10, 'fontWeight': 600},
                    'itemStyle': {'color': '#4f7fca'}, 'barMaxWidth': 22}],
    }
    if show_title:
        options['title'] = {'text': PROPELLA_DIMENSION_LABELS.get(dimension, dimension),
                            'left': 12, 'top': 8, 'textStyle': {'fontSize': 14}}
    return options
