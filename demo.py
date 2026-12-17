"""NiceGUI product demo for a text dataset observatory.

This is a visual prototype. All displayed datasets, samples and AI responses
are fixtures; no NFS directory or vLLM endpoint is accessed.
"""

from __future__ import annotations

import argparse
import random
from datetime import datetime

from nicegui import ui


DATASETS = [
    {
        'name': 'FineWeb Edu · Chinese', 'path': 'slm_dataset/fineweb/zh/edu',
        'source': 'Hugging Face', 'series': 'FineWeb', 'stage': '预训练',
        'task': '语言建模', 'domain': '通用 / 教育', 'size': '3.42 TB',
        'files': 248, 'subsets': 4, 'updated': '今天 08:42', 'status': '已索引',
        'description': '经过教育价值筛选的中文网页语料，包含正文、来源地址与质量分数。',
        'readme': '# FineWeb Edu · Chinese\n\nFineWeb Edu 中文子集。数据来自网页抓取，经过语言识别、去重与教育质量筛选。适用于大语言模型预训练。\n\n## 字段\n\n`text`：网页正文；`url`：来源链接；`score`：教育质量分数。',
        'tags': ['语言建模', '网页语料', '中文', '预训练', 'FineWeb', 'Hugging Face'],
    },
    {
        'name': 'DCLM Baseline', 'path': 'slm_dataset/dclm/baseline',
        'source': 'Hugging Face', 'series': 'DCLM', 'stage': '预训练',
        'task': '语言建模', 'domain': '通用', 'size': '1.18 TB',
        'files': 96, 'subsets': 3, 'updated': '昨天 21:18', 'status': '已索引',
        'description': '面向语言模型训练的高质量文本集合，按不同过滤策略组织子集。',
        'readme': '# DCLM Baseline\n\n开放的大规模语言模型预训练文本数据集。',
        'tags': ['语言建模', '英文', '预训练', 'DCLM', 'Hugging Face'],
    },
    {
        'name': 'OpenDataLab 指令语料', 'path': 'slm_dataset/opendatalab/instruction',
        'source': 'ModelScope', 'series': 'OpenDataLab', 'stage': '指令微调',
        'task': '指令跟随', 'domain': '通用 / 对话', 'size': '486 GB',
        'files': 72, 'subsets': 6, 'updated': '今天 07:35', 'status': '待更新',
        'description': '包含多轮指令与回复样本，按任务场景和语言拆分。',
        'readme': '# OpenDataLab 指令语料\n\n涵盖问答、摘要与写作任务的指令数据。',
        'tags': ['指令跟随', '多轮对话', '中文', '指令微调', 'OpenDataLab'],
    },
    {
        'name': '中文领域知识汇编', 'path': 'slm_dataset/domain_knowledge/zh',
        'source': 'ModelScope', 'series': '独立数据集', 'stage': '继续预训练',
        'task': '知识增强', 'domain': '科技 / 金融', 'size': '228 GB',
        'files': 39, 'subsets': 5, 'updated': '10 月 19 日', 'status': '已索引',
        'description': '科技与金融领域的结构化文本及来源元数据。',
        'readme': '# 中文领域知识汇编\n\n科技、金融领域公开文本。',
        'tags': ['知识增强', '中文', '继续预训练', '科技', '金融'],
    },
]

SAMPLES = [
    {'id': 'zh_00029817', 'text': '在机器学习系统中，数据质量往往决定模型能力的上限。清晰的来源记录、准确的字段描述与稳定的抽样策略，可以显著提高数据评估效率。', 'url': 'example.org/article/29817', 'score': 4.8, 'lang': 'zh'},
    {'id': 'zh_00071342', 'text': '城市绿地不仅改善局部微气候，也为居民提供日常活动空间。研究人员通常结合遥感影像与现场调查，评估绿地的可达性。', 'url': 'example.net/urban/71342', 'score': 4.5, 'lang': 'zh'},
    {'id': 'zh_00120364', 'text': '科学写作应区分观察、推断与结论。对数据来源和处理流程保持透明，有助于其他研究者复现结果。', 'url': 'example.edu/research/120364', 'score': 4.7, 'lang': 'zh'},
    {'id': 'zh_00146829', 'text': '开源软件的文档质量会影响首次使用体验。好的文档通常包含安装方式、示例、常见问题和版本变更记录。', 'url': 'example.com/docs/146829', 'score': 4.2, 'lang': 'zh'},
]

CSS = '''
:root { --bg:#f5f7f9; --ink:#172331; --muted:#697b8d; --line:#e6ebf0; --blue:#215fdb; --navy:#101f36; --green:#168563; }
body { background:var(--bg); color:var(--ink); font-family:Inter,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; }
.nicegui-content { padding:0 !important; }
.q-page { min-height:100vh; }
.shell { width:100%; min-height:100vh; align-items:stretch; gap:0 !important; flex-wrap:nowrap !important; }
.sidebar { flex:0 0 242px; min-height:100vh; padding:26px 15px; color:#dae4f0; background:var(--navy); position:sticky; top:0; align-self:flex-start; }
.brand { font-size:20px; font-weight:750; color:#fff; letter-spacing:-.035em; margin-bottom:4px; }
.brand-sub { font-size:11px; color:#8fa3b9; letter-spacing:.12em; margin-bottom:35px; }
.nav-caption { padding:8px 13px; margin:13px 0 4px; color:#7088a1; font-size:10px; font-weight:700; letter-spacing:.14em; }
.nav-btn { width:100%; justify-content:flex-start; text-align:left; border-radius:10px; color:#abc0d4; font-weight:500; padding:5px 10px; }
.nav-btn .q-btn__content { justify-content:flex-start; }
.nav-active { background:#25466d; color:#fff; }
.nav-btn:hover { background:#1b3451; color:#fff; }
.sidebar-bottom { margin-top:auto; border:1px solid #2a4562; border-radius:13px; padding:14px; background:#172c47; }
.sidebar-bottom .q-icon { color:#6dd6b5; }
.main { flex:1; min-width:0; padding:26px clamp(20px,3.3vw,54px) 60px; }
.topline { width:100%; justify-content:space-between; align-items:center; margin-bottom:35px; }
.crumb { color:#708195; font-size:13px; }
.top-search { width:min(330px,35vw); background:#fff; border:1px solid var(--line); border-radius:10px; }
.top-search .q-field__control:before, .top-search .q-field__control:after { display:none; }
.demo-badge { border:1px solid #e7c788; color:#966719; background:#fff8e9; border-radius:6px; padding:5px 9px; font-size:11px; font-weight:700; }
.page-title { font-size:30px; font-weight:740; letter-spacing:-.05em; line-height:1.18; margin:0; }
.page-subtitle { color:var(--muted); font-size:13px; margin:8px 0 0; }
.section-head { width:100%; justify-content:space-between; align-items:center; margin:31px 0 14px; }
.section-title { font-size:17px; font-weight:700; letter-spacing:-.02em; }
.link-btn { color:var(--blue); font-size:12px; font-weight:650; }
.kpi-grid { width:100%; display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:14px; margin-top:26px; }
.panel { background:#fff; border:1px solid var(--line); border-radius:14px; box-shadow:0 4px 14px rgba(27,54,89,.025); }
.kpi { min-height:131px; padding:18px 20px; }
.kpi-label { color:#708195; font-size:12px; }
.kpi-value { font-size:29px; font-weight:730; letter-spacing:-.045em; line-height:1.2; margin:10px 0 3px; }
.kpi-note { color:#7890a3; font-size:11px; }
.kpi-icon { width:32px; height:32px; border-radius:9px; display:grid; place-items:center; background:#eef4ff; color:var(--blue); }
.charts { display:grid; grid-template-columns:1.05fr 1fr .9fr; gap:14px; width:100%; }
.chart-card { min-height:250px; padding:20px; }
.chart-title { font-size:14px; font-weight:700; margin-bottom:3px; }
.chart-subtitle { font-size:11px; color:#8898a8; margin-bottom:24px; }
.bar-row { display:grid; width:100%; grid-template-columns:75px 1fr 37px; align-items:center; gap:10px; margin:15px 0; font-size:11px; color:#526579; }
.bar-track { height:8px; background:#edf1f6; border-radius:9px; overflow:hidden; }
.bar-fill { height:100%; border-radius:9px; background:#3b74e8; }
.bar-fill.alt { background:#70a3ed; }.bar-fill.soft { background:#abc8f5; }
.donut { width:134px; height:134px; border-radius:50%; background:conic-gradient(#3672e6 0 64%,#71a1ef 64% 87%,#d5e3fa 87% 100%); display:grid; place-items:center; }
.donut-hole { width:92px; height:92px; border-radius:50%; background:#fff; display:grid; place-content:center; text-align:center; font-weight:750; font-size:18px; line-height:1.2; }
.legend { font-size:11px; color:#526579; }
.legend-dot { width:8px; height:8px; border-radius:50%; display:inline-block; margin-right:5px; }
.catalog { width:100%; overflow:hidden; }
.catalog-head { width:100%; align-items:center; padding:16px 18px; border-bottom:1px solid var(--line); gap:10px; }
.filter-input { width:250px; max-width:100%; border:1px solid var(--line); border-radius:8px; background:#f9fbfd; }
.filter-input .q-field__control:before, .filter-input .q-field__control:after { display:none; }
.filter-select { min-width:124px; border:1px solid var(--line); border-radius:8px; background:#f9fbfd; }
.filter-select .q-field__control:before, .filter-select .q-field__control:after { display:none; }
.table-head { display:grid; grid-template-columns: minmax(220px,2.4fr) minmax(100px,1fr) minmax(105px,1.2fr) 80px 90px 92px; gap:13px; padding:10px 20px; color:#8796a6; background:#f9fbfd; font-size:11px; font-weight:700; }
.dataset-row { display:grid; grid-template-columns: minmax(220px,2.4fr) minmax(100px,1fr) minmax(105px,1.2fr) 80px 90px 92px; gap:13px; padding:15px 20px; border-top:1px solid #edf0f3; align-items:center; cursor:pointer; }
.dataset-row:hover { background:#f8fbff; }
.dataset-name { font-size:13px; font-weight:700; color:#26384c; }
.dataset-path { color:#91a0af; font:10px ui-monospace,SFMono-Regular,monospace; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.row-text { color:#5c6d7d; font-size:12px; }
.status-ok { color:#168563; background:#e8f7f1; border-radius:5px; padding:4px 7px; font-size:10px; font-weight:700; }
.status-warn { color:#a96a19; background:#fff5e5; border-radius:5px; padding:4px 7px; font-size:10px; font-weight:700; }
.detail-dialog .q-dialog__inner > div { width:min(1080px,94vw); max-width:1080px; max-height:92vh; border-radius:16px; }
.detail-header { padding:22px 26px 14px; border-bottom:1px solid var(--line); }
.detail-body { padding:22px 26px 30px; }
.tag-pill { background:#eaf1ff; color:#3560a8; border:1px solid #d5e3fc; padding:5px 9px; border-radius:6px; font-size:11px; margin:0 6px 7px 0; }
.meta-label { color:#8a9aaa; font-size:11px; margin-bottom:3px; }
.meta-value { color:#35475b; font-size:12px; font-weight:650; }
.readme-box { background:#f8fafc; border:1px solid var(--line); border-radius:10px; padding:16px; color:#4b5d70; line-height:1.7; white-space:pre-wrap; font-size:12px; }
.sample-card { border:1px solid var(--line); border-radius:10px; padding:13px 15px; margin-top:10px; }
.sample-id { color:#7890a5; font:10px ui-monospace,SFMono-Regular,monospace; }
.sample-text { font-size:13px; line-height:1.7; margin:7px 0; }
.sample-foot { color:#8595a5; font-size:10px; }
@media(max-width:1100px){ .sidebar{flex-basis:200px} .kpi-grid{grid-template-columns:repeat(2,minmax(0,1fr))}.charts{grid-template-columns:1fr 1fr}.charts .chart-card:last-child{grid-column:span 2}.table-head,.dataset-row{grid-template-columns:minmax(180px,2fr) 100px 90px 80px}.table-head>*:nth-child(3),.dataset-row>*:nth-child(3),.table-head>*:nth-child(6),.dataset-row>*:nth-child(6){display:none;} }
@media(max-width:720px){ .sidebar{display:none}.main{padding:18px 14px 40px}.topline{margin-bottom:24px}.top-search{display:none}.page-title{font-size:25px}.kpi-grid{grid-template-columns:1fr 1fr;gap:9px}.kpi{min-height:108px;padding:13px}.kpi-value{font-size:23px}.charts{grid-template-columns:1fr}.charts .chart-card:last-child{grid-column:auto}.catalog-head{flex-wrap:wrap}.filter-input{width:100%}.table-head,.dataset-row{grid-template-columns:minmax(120px,1fr) 75px 75px; gap:7px; padding-left:12px;padding-right:12px}.table-head>*:nth-child(2),.dataset-row>*:nth-child(2),.table-head>*:nth-child(3),.dataset-row>*:nth-child(3),.table-head>*:nth-child(6),.dataset-row>*:nth-child(6){display:none;} }
'''


def text(value: str, css: str = ''):
    return ui.label(value).classes(css)


def nav_button(label: str, icon: str, active: bool = False):
    button = ui.button(label, icon=icon, on_click=lambda: ui.notify(f'「{label}」为后续模块设计')).props('flat no-caps')
    button.classes(f'nav-btn {"nav-active" if active else ""}')


def metric(label: str, value: str, note: str, icon: str):
    with ui.column().classes('panel kpi gap-0'):
        with ui.row().classes('w-full items-center justify-between'):
            text(label, 'kpi-label')
            ui.icon(icon).classes('kpi-icon')
        text(value, 'kpi-value')
        text(note, 'kpi-note')


def bar(label: str, percent: int, tone: str = ''):
    with ui.element('div').classes('bar-row'):
        text(label)
        with ui.element('div').classes('bar-track'):
            ui.element('div').classes(f'bar-fill {tone}').style(f'width:{percent}%')
        text(f'{percent}%')


def detail_dialog(dataset: dict):
    with ui.dialog().classes('detail-dialog') as dialog, ui.card().classes('p-0 gap-0'):
        with ui.column().classes('detail-header w-full gap-1'):
            with ui.row().classes('w-full items-start justify-between'):
                with ui.column().classes('gap-0'):
                    text('数据集详情 / 演示数据', 'text-xs text-blue-700 font-bold')
                    text(dataset['name'], 'text-2xl font-bold tracking-tight')
                    text(dataset['path'], 'dataset-path mt-1')
                ui.button(icon='close', on_click=dialog.close).props('flat round color=grey-7')
            with ui.row().classes('gap-2 mt-3'):
                ui.badge(dataset['source']).props('outline color=blue-7')
                ui.badge(dataset['status']).props('outline color=green-7')
                text(f"{dataset['subsets']} 个子集 · {dataset['files']} 个文件 · {dataset['size']}", 'row-text self-center')
        with ui.column().classes('detail-body w-full gap-4'):
            with ui.tabs().classes('w-full text-blue-8') as tabs:
                intro = ui.tab('智能介绍')
                readme = ui.tab('原始 README')
                tags = ui.tab('标签画像')
                samples = ui.tab('抽样记录')
            with ui.tab_panels(tabs, value=intro).classes('w-full'):
                with ui.tab_panel(intro):
                    with ui.row().classes('w-full justify-between items-center mb-3'):
                        text('数据集简介', 'section-title')
                        ui.button('重新生成介绍', icon='auto_awesome', on_click=lambda: ui.notify('演示页面：实际版本将调用 YAML 中配置的 vLLM endpoint')).props('outline no-caps size=sm')
                    text(dataset['description'], 'text-sm leading-7 text-slate-700')
                    with ui.row().classes('w-full gap-7 mt-5'):
                        for label, value in [('任务类型', dataset['task']), ('所属系列', dataset['series']), ('训练阶段', dataset['stage']), ('领域', dataset['domain'])]:
                            with ui.column().classes('gap-0'):
                                text(label, 'meta-label')
                                text(value, 'meta-value')
                    text('来源依据：README.md + 样本摘要 · 生成结果支持人工编辑和版本记录', 'text-xs text-slate-400 mt-6')
                with ui.tab_panel(readme):
                    text('原始 README.md', 'section-title mb-3')
                    text(dataset['readme'], 'readme-box')
                with ui.tab_panel(tags):
                    with ui.row().classes('w-full justify-between items-center mb-3'):
                        text('自动标签 · 按维度管理', 'section-title')
                        ui.button('重新识别标签', icon='auto_awesome', on_click=lambda: ui.notify('演示页面：实际版本将读取 README 和样本后请求 vLLM')).props('outline no-caps size=sm')
                    for label, value in [('任务类型', dataset['task']), ('来源组织', dataset['source']), ('所属系列', dataset['series']), ('领域', dataset['domain']), ('训练阶段', dataset['stage']), ('语言', '中文 / 英文'), ('数据形态', '纯文本'), ('许可与风险', '待核实')]:
                        with ui.row().classes('w-full items-center py-2 border-b border-slate-100'):
                            text(label, 'w-28 text-xs text-slate-500')
                            text(value, 'tag-pill')
                    text('每个标签在正式版本中将保存证据、置信度和人工修订记录。', 'text-xs text-slate-400 mt-4')
                with ui.tab_panel(samples):
                    sample_holder = ui.column().classes('w-full gap-0')

                    def show_samples():
                        sample_holder.clear()
                        with sample_holder:
                            for sample in random.sample(SAMPLES, len(SAMPLES)):
                                with ui.column().classes('sample-card w-full gap-0'):
                                    text(sample['id'], 'sample-id')
                                    text(sample['text'], 'sample-text')
                                    text(f"url: {sample['url']}   ·   score: {sample['score']}   ·   lang: {sample['lang']}", 'sample-foot')

                    with ui.row().classes('w-full justify-between items-center mb-2'):
                        text('格式化样本预览', 'section-title')
                        ui.button('重新随机抽样', icon='shuffle', on_click=show_samples).props('outline no-caps size=sm')
                    text('演示显示 4 条；实际页面默认随机读取 100 条，并支持选择子集、seed 与字段。', 'text-xs text-slate-400')
                    show_samples()
    dialog.open()


def main_page():
    ui.page_title('数据集观测台 · 页面方案演示')
    ui.add_css(CSS)
    with ui.row().classes('shell'):
        with ui.column().classes('sidebar gap-0'):
            with ui.row().classes('items-center gap-2'):
                ui.icon('dataset').classes('text-3xl text-blue-300')
                text('数阁平台', 'brand')
            text('DATASET OBSERVATORY', 'brand-sub')
            text('工作台', 'nav-caption')
            nav_button('总览大盘', 'space_dashboard', active=True)
            nav_button('数据集目录', 'folder_open')
            nav_button('全局搜索', 'search')
            text('分析与治理', 'nav-caption')
            nav_button('标签画像', 'sell')
            nav_button('质量规则', 'fact_check')
            nav_button('数据集对比', 'compare_arrows')
            nav_button('导出任务', 'ios_share')
            text('系统', 'nav-caption')
            nav_button('数据源与扫描', 'sync')
            nav_button('模型与配置', 'settings')
            with ui.column().classes('sidebar-bottom gap-1'):
                with ui.row().classes('items-center gap-2'):
                    ui.icon('check_circle', size='17px')
                    text('目录扫描正常', 'text-xs font-semibold text-white')
                text('每 5 分钟检查目录变化', 'text-xs text-slate-400')
                text('上次扫描 · 今天 09:35', 'text-xs text-slate-400')

        with ui.column().classes('main gap-0'):
            with ui.row().classes('topline'):
                text('工作台  /  总览大盘', 'crumb')
                with ui.row().classes('items-center gap-3'):
                    ui.input(placeholder='搜索名称、路径、标签…').props('dense borderless').classes('top-search').on('keydown.enter', lambda: ui.notify('可使用下方目录筛选查看演示结果'))
                    text('交互原型 · 模拟数据', 'demo-badge')
            with ui.row().classes('w-full items-end justify-between'):
                with ui.column().classes('gap-0'):
                    text('数据集总览', 'page-title')
                    text('掌握存储分布、数据资产和最新扫描状态。', 'page-subtitle')
                ui.button('立即扫描', icon='sync', on_click=lambda: ui.notify('演示页面：正式版本执行增量扫描')).props('color=primary no-caps')

            with ui.element('div').classes('kpi-grid'):
                metric('数据集总数', '1,284', '覆盖 4 个数据根目录', 'dataset')
                metric('已索引文件', '38,629', '较上次扫描 +42', 'description')
                metric('数据总量', '8.74 TB', 'NFS 数据文件占用', 'hard_drive')
                metric('待处理任务', '12', '8 个标签 · 4 个统计', 'pending_actions')

            with ui.row().classes('section-head'):
                text('资产分布', 'section-title')
                text('按已索引数据集统计 · 示例数据', 'text-xs text-slate-400')
            with ui.element('div').classes('charts'):
                with ui.column().classes('panel chart-card gap-0'):
                    text('训练阶段', 'chart-title')
                    text('按数据集数量占比', 'chart-subtitle')
                    bar('预训练', 58)
                    bar('指令微调', 24, 'alt')
                    bar('继续预训练', 13, 'soft')
                    bar('其他', 5, 'soft')
                with ui.column().classes('panel chart-card gap-0'):
                    text('所属系列 TOP 5', 'chart-title')
                    text('按存储空间占比', 'chart-subtitle')
                    bar('FineWeb', 39)
                    bar('DCLM', 25, 'alt')
                    bar('OpenDataLab', 18, 'soft')
                    bar('其他', 18, 'soft')
                with ui.column().classes('panel chart-card gap-0'):
                    text('数据来源', 'chart-title')
                    text('按数据集数量占比', 'chart-subtitle')
                    with ui.row().classes('w-full justify-center mt-1 mb-4'):
                        with ui.element('div').classes('donut'):
                            with ui.element('div').classes('donut-hole'):
                                text('1,284')
                                text('数据集', 'text-xs text-slate-400 font-normal')
                    with ui.row().classes('w-full justify-between legend'):
                        text('● Hugging Face  64%', 'text-blue-700')
                        text('● ModelScope  23%', 'text-blue-400')
                    text('● 其他 / 待识别  13%', 'legend text-slate-400 mt-2')

            with ui.row().classes('section-head'):
                text('最近数据集', 'section-title')
                text('点击行查看介绍、README、标签和样本', 'text-xs text-slate-400')
            with ui.column().classes('panel catalog gap-0'):
                with ui.row().classes('catalog-head'):
                    query_input = ui.input(placeholder='筛选名称 / 路径 / 标签').props('dense borderless').classes('filter-input')
                    source_select = ui.select(['全部来源', 'Hugging Face', 'ModelScope'], value='全部来源').props('dense borderless').classes('filter-select')
                    stage_select = ui.select(['全部阶段', '预训练', '指令微调', '继续预训练'], value='全部阶段').props('dense borderless').classes('filter-select')
                    ui.space()
                    text('每 5 分钟自动刷新', 'text-xs text-slate-400')
                with ui.element('div').classes('table-head'):
                    for heading in ('数据集', '来源', '标签', '大小', '更新时间', '状态'):
                        text(heading)
                rows_holder = ui.column().classes('w-full gap-0')

                def render_rows():
                    rows_holder.clear()
                    query = (query_input.value or '').lower().strip()
                    rows = [item for item in DATASETS if
                            (not query or query in (item['name'] + item['path'] + ' '.join(item['tags'])).lower())
                            and (source_select.value == '全部来源' or item['source'] == source_select.value)
                            and (stage_select.value == '全部阶段' or item['stage'] == stage_select.value)]
                    with rows_holder:
                        if not rows:
                            text('没有匹配的数据集', 'w-full text-center text-slate-400 py-8')
                        for item in rows:
                            with ui.element('div').classes('dataset-row').on('click', lambda _, d=item: detail_dialog(d)):
                                with ui.column().classes('gap-0 min-w-0'):
                                    text(item['name'], 'dataset-name')
                                    text(item['path'], 'dataset-path')
                                text(item['source'], 'row-text')
                                text(f"{item['task']} · {item['stage']}", 'row-text')
                                text(item['size'], 'row-text font-semibold')
                                text(item['updated'], 'row-text')
                                text(item['status'], 'status-ok' if item['status'] == '已索引' else 'status-warn')

                query_input.on_value_change(lambda _: render_rows())
                source_select.on_value_change(lambda _: render_rows())
                stage_select.on_value_change(lambda _: render_rows())
                render_rows()
            text('页面原型使用模拟数据；扫描、vLLM、抽样与导出按钮仅展示预期交互。', 'text-xs text-slate-400 mt-5')


ui.page('/')(main_page)


if __name__ in {'__main__', '__mp_main__'}:
    parser = argparse.ArgumentParser()
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8790)
    args = parser.parse_args()
    ui.run(host=args.host, port=args.port, title='数据集观测台 · 页面方案演示', reload=False, show=False)
