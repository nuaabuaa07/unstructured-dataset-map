"""Training-oriented dataset discovery and collection into directory Groups."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from queue import Empty, Queue

from nicegui import ui

from .exploration_logic import (candidate_assessment, dataset_tags, distinct_selected_bytes,
                                infer_intent, keyword_match_rank, matches_filters)
from .metadata_schema import load_metadata_spec
from .readers import sample_dataset
from .services import PlatformService
from .discovery_agent import apply_proposal, run_agent
from .ui_common import format_bytes, has_management_access, label, shell


FACETS = (
    ('task_type', '任务类型'), ('domain', '领域'), ('language', '语言'),
    ('data_structure', '数据结构'), ('license', '许可证'),
)
STAGES = ('预训练', '持续预训练', '监督微调', '偏好训练', '强化学习', '评测')


def dataset_exploration_page(service: PlatformService):
    user, main = shell(service, '/datasets', '数据集探索', '按训练需求找到候选数据集，验证后收集到目录探索的 Group。')
    if not user:
        return
    uid = user['id']
    items = service.datasets_for_exploration(uid)
    by_id = {item['id']: item for item in items}
    schema, _ = load_metadata_spec(service.config)
    dimensions = schema['dimensions']
    selected_ids: set[int] = set()
    compare_ids: set[int] = set()
    group_membership: dict[str, list[str]] = {}
    groups = service.groups(uid)
    endpoint_groups = service.endpoint_groups(uid)
    group_options = {item['id']: item['name'] for item in endpoint_groups}
    default_group_id = service.settings(uid).get('metadata_llm_group_id')
    if default_group_id not in group_options:
        default_group_id = endpoint_groups[0]['id'] if endpoint_groups else None
    chat_messages: list[dict[str, str]] = []
    chat_busy = False
    chat_progress = Queue()
    result_page = 0
    result_page_size = 24
    main.classes('discovery-main')

    def refresh_membership():
        group_membership.clear()
        for group in service.groups(uid):
            for entry in group['items']:
                if entry['item_kind'] == 'dataset':
                    group_membership.setdefault(entry['path'], []).append(group['name'])

    refresh_membership()
    with main:
        with ui.column().classes('surface discovery-hero w-full mt-4 gap-3'):
            with ui.row().classes('w-full items-center gap-3'):
                ui.icon('travel_explore', size='28px').classes('text-blue-600')
                with ui.column().classes('gap-0 flex-1'):
                    label('从训练目标出发，找到可用的数据', 'text-lg font-bold')
                    label('条件取自已有标签；适配理由和待确认项都会显示依据。', 'text-xs soft')
            with ui.row().classes('w-full items-end gap-2'):
                intent_input = ui.input(placeholder='例如：中文法律问答 SFT 数据').props(
                    'outlined dense clearable').classes('flex-1 min-w-56')
                ui.button('搜索', icon='search', on_click=lambda: apply_intent()).props(
                    'color=primary no-caps').tooltip('从输入中识别已定义的标签，不调用模型')
            with ui.row().classes('w-full items-center gap-2 flex-wrap'):
                label('快捷场景', 'tiny soft')
                for stage in STAGES:
                    ui.button(stage, on_click=lambda s=stage: choose_stage(s)).props(
                        'outline dense no-caps size=sm')
                ui.button('清空条件', icon='restart_alt', on_click=lambda: clear_filters()).props(
                    'flat dense no-caps size=sm')

        with ui.element('div').classes('discovery-layout w-full mt-4'):
            with ui.column().classes('discovery-left gap-3 min-w-0'):
                with ui.column().classes('surface discovery-filters gap-3 w-full'):
                    label('筛选条件', 'section-title')
                    stage_select = ui.select(list(STAGES), value=[], label='训练阶段',
                                             multiple=True).props(
                        'outlined dense use-chips options-dense clearable').classes('w-full')
                    keyword_input = ui.input(placeholder='名称、路径、介绍、标签', label='关键词').props(
                        'outlined dense clearable debounce=300').classes('w-full')
                    facet_controls = {}
                    for key, title in FACETS:
                        counts = Counter(value for item in items
                                         for value in set(dataset_tags(item).get(key, [])))
                        values = [value for value, _ in counts.most_common(200)]
                        if values:
                            facet_controls[key] = ui.select(values, value=[], label=title,
                                                             multiple=True).props(
                                'outlined dense use-chips options-dense clearable').classes('w-full')
                            if len(counts) > len(values):
                                label(f'{title}还有 {len(counts) - len(values):,} 个较少见标签，'
                                      '可用关键词检索', 'tiny soft')
                    label('所有选中条件按“或”匹配，命中任意标签或关键词即可显示；不选条件时显示全部。',
                          'tiny soft leading-5')
                with ui.column().classes('surface discovery-basket gap-3 w-full'):
                    with ui.row().classes('w-full items-center gap-2'):
                        ui.icon('inventory_2', size='20px').classes('text-blue-600')
                        label('本次待选', 'section-title')
                    basket_summary = label('', 'text-xs soft')
                    basket_holder = ui.column().classes('w-full gap-2 discovery-basket-items')
                    with ui.row().classes('w-full items-center justify-between'):
                        label('目标 Group', 'text-xs font-semibold')
                        ui.button('前往目录探索', icon='arrow_outward', on_click=lambda: ui.navigate.to(
                            '/directory', new_tab=True)).props('flat dense no-caps size=sm')
                    group_mode = ui.toggle({'existing': '已有 Group', 'new': '新建 Group'},
                                           value='existing' if groups else 'new').props('dense no-caps').classes('w-full')
                    group_select = ui.select({group['id']: group['name'] for group in groups},
                                             value=groups[0]['id'] if groups else None,
                                             label='选择 Group').props('outlined dense').classes('w-full')
                    new_group_name = ui.input('新 Group 名称').props('outlined dense').classes('w-full')
                    parent_select = ui.select({0: '顶层', **{group['id']: group['name'] for group in groups}},
                                              value=0, label='上级 Group').props('outlined dense').classes('w-full')
                    save_button = ui.button('保存到 Group', icon='playlist_add_check',
                                            on_click=lambda: save_group()).props('color=primary no-caps').classes('w-full')
                    label('Group 与“目录探索”共用；保存的是数据集引用，不复制数据文件。', 'tiny soft leading-5')
            ui.element('div').classes('discovery-resize-handle discovery-resize-left').tooltip('左右拖动，调整筛选与待选区域宽度')
            with ui.column().classes('discovery-results gap-3 min-w-0'):
                with ui.row().classes('discovery-results-toolbar w-full items-center gap-2'):
                    result_summary = label('', 'text-sm font-semibold')
                    ui.space()
                    compare_button = ui.button('比较已选 (0)', icon='compare_arrows',
                                               on_click=lambda: show_comparison()).props('outline dense no-caps')
                    sort_select = ui.select({'recommended': '优先匹配', 'name': '按名称',
                                             'size': '按规模'}, value='recommended').props(
                        'outlined dense options-dense').classes('w-32')
                active_conditions = ui.row().classes('w-full gap-1 flex-wrap')
                result_holder = ui.column().classes('w-full gap-3')
                more_holder = ui.row().classes('w-full justify-center')
            ui.element('div').classes('discovery-resize-handle discovery-resize-right').tooltip('左右拖动，调整 AI Chat 宽度')
            with ui.column().classes('surface discovery-chat gap-2 min-w-0'):
                with ui.row().classes('w-full items-center gap-2'):
                    ui.icon('auto_awesome', size='20px').classes('text-blue-600')
                    label('AI Chat', 'section-title')
                chat_group = ui.select(group_options, value=default_group_id,
                                       label='Endpoint Group').props('outlined dense').classes('w-full')
                label('告诉我训练目标，我会查询目录、核对样本，帮你收集到 Group。', 'tiny soft leading-5')
                allow_web = ui.switch('必要时搜索公共资料', value=True).props('dense').classes('text-xs')
                chat_status = label('', 'tiny text-blue-600')
                chat_holder = ui.column().classes('ai-chat-messages discovery-chat-messages w-full gap-2')
                with ui.row().classes('w-full gap-1 flex-wrap'):
                    ui.button('推荐训练数据', on_click=lambda: ask_preset(
                        '请根据当前目录推荐适合模型训练的数据集，并说明适用阶段、依据和待确认风险。')).props(
                        'flat dense no-caps size=sm')
                    ui.button('比较候选', on_click=lambda: ask_preset(
                        '请比较当前加入比较的数据集，查看样本并说明各自适合的训练场景和风险。')).props(
                        'flat dense no-caps size=sm')
                    ui.button('整理进 Group', on_click=lambda: ask_preset(
                        '请把本次待选的数据集整理进 Group，先问我想使用的 Group 名称。')).props(
                        'flat dense no-caps size=sm')
                with ui.row().classes('w-full items-end gap-1 flex-nowrap'):
                    chat_input = ui.textarea(placeholder='描述你的用数需求…').props(
                        'outlined dense autogrow maxlength=4000 rows=1').classes('flex-1 min-w-0')
                    send_button = ui.button(icon='send').props('color=primary round')

    def current_filters() -> dict[str, set[str]]:
        filters = {}
        if stage_select.value:
            filters['training_stage'] = set(stage_select.value)
        for key, control in facet_controls.items():
            if control.value:
                filters[key] = set(control.value)
        return filters

    def switch_group_mode():
        create = group_mode.value == 'new' or not groups
        group_select.set_visibility(not create)
        new_group_name.set_visibility(create)
        parent_select.set_visibility(create)

    def update_basket():
        chosen = [by_id[dataset_id] for dataset_id in selected_ids if dataset_id in by_id]
        size, nested = distinct_selected_bytes(chosen)
        basket_summary.text = f'{len(chosen)} 个数据集 · 约 {format_bytes(size)}' + (
            ' · 已排除父子层级重复体积' if nested else '')
        basket_holder.clear()
        with basket_holder:
            if not chosen:
                label('从中间候选卡片加入数据集。', 'tiny soft')
            for item in sorted(chosen, key=lambda entry: entry['name']):
                with ui.row().classes('w-full items-center gap-1 discovery-basket-row'):
                    label(item['name'], 'text-xs flex-1 min-w-0 path-clip').tooltip(item['path'])
                    ui.button(icon='close', on_click=lambda d=item: toggle_selected(d['id'])).props(
                        'flat round dense size=xs')
        save_button.disable() if not chosen else save_button.enable()

    def toggle_selected(dataset_id: int):
        if dataset_id in selected_ids:
            selected_ids.remove(dataset_id)
        else:
            selected_ids.add(dataset_id)
        update_basket()
        render_results()

    def choose_stage(stage: str):
        selected = set(stage_select.value or [])
        if stage in selected:
            selected.remove(stage)
        else:
            selected.add(stage)
        stage_select.value = sorted(selected)
        render_results()

    def clear_filters():
        intent_input.value = ''
        keyword_input.value = ''
        stage_select.value = []
        for control in facet_controls.values():
            control.value = []
        render_results()

    def apply_intent():
        nonlocal result_page
        result_page = 0
        inferred = infer_intent(intent_input.value or '', dimensions)
        if not inferred:
            keyword_input.value = intent_input.value or ''
            ui.notify('未识别到结构化标签，已作为关键词搜索', type='info')
        else:
            stage = inferred.pop('training_stage', set())
            stage_select.value = sorted(stage)
            for key, control in facet_controls.items():
                control.value = sorted(inferred.get(key, set()) & set(control.options))
            keyword_input.value = ''
            ui.notify('已提取可编辑的筛选条件')
        render_results()

    async def show_sample(item: dict):
        with ui.dialog() as dialog, ui.card().classes('w-[min(900px,94vw)] max-h-[90vh] overflow-y-auto gap-3'):
            with ui.row().classes('w-full items-center'):
                label(f"样本预览 · {item['name']}", 'section-title flex-1')
                ui.button(icon='close', on_click=dialog.close).props('flat round dense')
            label('有界抽样，仅供初步判断；不代表整个数据集的质量和分布。', 'tiny soft')
            sample_holder = ui.column().classes('w-full gap-2')
        dialog.open()
        with sample_holder:
            label('正在读取样本…', 'soft text-xs')
        try:
            result = await asyncio.to_thread(sample_dataset, item, 8)
            sample_holder.clear()
            with sample_holder:
                label(result['scope'], 'tiny soft')
                for record in result['records']:
                    with ui.column().classes('record-card gap-1'):
                        label(record['file'], 'tiny soft')
                        ui.code(json.dumps(record['record'], ensure_ascii=False, indent=2),
                                language='json').classes('w-full')
                if not result['records']:
                    label('未读到可展示的样本。', 'soft')
        except Exception as exc:
            sample_holder.clear()
            with sample_holder:
                label(str(exc), 'text-red-600 text-xs')

    def toggle_compare(dataset_id: int):
        if dataset_id in compare_ids:
            compare_ids.remove(dataset_id)
        elif len(compare_ids) >= 4:
            ui.notify('最多比较 4 个数据集', type='warning')
            return
        else:
            compare_ids.add(dataset_id)
        render_results()

    def render_chat():
        chat_holder.clear()
        with chat_holder:
            if not chat_messages:
                with ui.column().classes('ai-chat-empty w-full gap-1'):
                    label('例如：我要做中文法律问答 SFT，先帮我找候选，再看看样本是否合适。', 'text-xs soft')
                    label('也可以追问“比较前两个”“只保留中文”“把这些加入法律 SFT Group”。', 'tiny soft')
            for message in chat_messages:
                sent = message['role'] == 'user'
                with ui.column().classes('ai-chat-message ' + ('ai-chat-user' if sent else 'ai-chat-assistant')):
                    label('你' if sent else '数阁 AI', 'tiny font-semibold')
                    label(message['content'], 'text-xs whitespace-pre-wrap')
                    if message.get('events'):
                        with ui.expansion('查看查询过程', icon='manage_search').classes('w-full text-xs'):
                            for event in message['events']:
                                label(event, 'tiny soft')
                    for dataset_id in message.get('dataset_ids', []):
                        item = by_id.get(dataset_id)
                        if item:
                            with ui.row().classes('w-full items-center gap-1'):
                                ui.link(f"#{dataset_id} {item['name']}", f'/details/{dataset_id}',
                                        new_tab=True).classes('text-xs flex-1 min-w-0 break-all')
                                ui.button('待选', on_click=lambda i=dataset_id: add_from_compare(i)).props('flat dense size=sm')
                    for source in message.get('sources', []):
                        ui.link(source['title'] or source['url'], source['url'], new_tab=True).classes('text-xs break-all')
                    if message.get('proposal') and not message.get('applied') and not message.get('superseded'):
                        plan = message['proposal']
                        target = plan.get('new_group_name') or next(
                            (g['name'] for g in groups if g['id'] == plan.get('group_id')), str(plan.get('group_id')))
                        label(f"添加清单：{len(plan['dataset_ids'])} 个 → {target}", 'text-xs font-semibold')
                        for i in plan['dataset_ids']:
                            label(f"#{i} {by_id.get(i, {}).get('name', '数据集已变更')}", 'tiny soft')
                        label('点击按钮，或回复“确认加入”。', 'tiny soft')
                        ui.button('确认加入 Group', icon='playlist_add_check',
                                  on_click=lambda m=message: commit_chat_group(m)).props('outline dense no-caps')
        ui.run_javascript("""
            const box = document.querySelector('.discovery-chat-messages');
            if (box) box.scrollTop = box.scrollHeight;
        """)

    def setup_resizable_layout():
        ui.run_javascript("""
            (() => {
                const layout = document.querySelector('.discovery-layout');
                if (!layout || layout.dataset.resizeReady) return;
                layout.dataset.resizeReady = '1';
                const key = 'atlas-discovery-pane-widths-v1';
                const minLeft = 185, minRight = 250, minMiddle = 320;
                let left = 220, right = 300;
                try {
                    const saved = JSON.parse(localStorage.getItem(key) || '{}');
                    if (Number.isFinite(saved.left)) left = saved.left;
                    if (Number.isFinite(saved.right)) right = saved.right;
                } catch (_) {}
                const apply = () => {
                    if (window.innerWidth <= 1100) return;
                    const available = layout.clientWidth - 16 - minMiddle;
                    left = Math.max(minLeft, Math.min(left, 450, available - minRight));
                    right = Math.max(minRight, Math.min(right, 500, available - left));
                    layout.style.setProperty('--discovery-left-width', left + 'px');
                    layout.style.setProperty('--discovery-right-width', right + 'px');
                };
                apply();
                for (const [side, selector] of [['left', '.discovery-resize-left'],
                                                ['right', '.discovery-resize-right']]) {
                    const handle = layout.querySelector(selector);
                    handle.addEventListener('pointerdown', event => {
                        if (window.innerWidth <= 1100) return;
                        event.preventDefault();
                        handle.setPointerCapture(event.pointerId);
                        layout.classList.add('discovery-resizing');
                        const startX = event.clientX;
                        const startWidth = side === 'left' ? left : right;
                        const move = moveEvent => {
                            const delta = moveEvent.clientX - startX;
                            if (side === 'left') left = startWidth + delta;
                            else right = startWidth - delta;
                            apply();
                        };
                        const stop = () => {
                            handle.removeEventListener('pointermove', move);
                            handle.removeEventListener('pointerup', stop);
                            handle.removeEventListener('pointercancel', stop);
                            layout.classList.remove('discovery-resizing');
                            localStorage.setItem(key, JSON.stringify({left, right}));
                        };
                        handle.addEventListener('pointermove', move);
                        handle.addEventListener('pointerup', stop);
                        handle.addEventListener('pointercancel', stop);
                    });
                }
                new ResizeObserver(apply).observe(layout);
            })();
        """)

    def ask_preset(question: str):
        if chat_busy:
            return
        chat_input.value = question
        return send_chat()

    def commit_chat_group(message):
        if message.get('applied') or message.get('superseded') or chat_busy:
            return
        try:
            result = apply_proposal(service, uid, message['proposal'])
            message['applied'] = True
            message['content'] += f"\n已保存到 {result['name']}：新增 {result['added']} 个，已有 {result['existing']} 个。"
            groups[:] = service.groups(uid)
            group_select.options = {g['id']: g['name'] for g in groups}
            group_select.value = result['group_id']
            parent_select.options = {0: '顶层', **{g['id']: g['name'] for g in groups}}
            group_mode.value = 'existing'
            switch_group_mode()
            refresh_membership()
            render_results()
            render_chat()
            ui.notify('已加入目录探索的 Group', type='positive')
        except Exception as exc:
            ui.notify(str(exc), type='negative')

    def update_chat_progress():
        try:
            while True:
                chat_status.text = chat_progress.get_nowait()
        except Empty:
            pass

    async def send_chat():
        nonlocal chat_busy
        if chat_busy:
            return
        question = str(chat_input.value or '').strip()
        if not question:
            return
        if question in {'确认', '确认加入', '确认加入 Group'}:
            pending = next((m for m in reversed(chat_messages) if m.get('proposal') and not m.get('applied') and not m.get('superseded')), None)
            if pending:
                chat_input.value = ''
                commit_chat_group(pending)
                return
        if not chat_group.value:
            ui.notify('请先在“配置”中创建并选择 Endpoint Group', type='warning')
            return
        for message in chat_messages:
            if message.get('proposal') and not message.get('applied'):
                message['superseded'] = True
        history = list(chat_messages)
        chat_busy = True
        chat_messages.append({'role': 'user', 'content': question})
        chat_input.value = ''
        chat_input.disable()
        send_button.disable()
        render_chat()
        try:
            result = await asyncio.to_thread(run_agent, service, uid, int(chat_group.value), question, history,
                {'filters': {k: sorted(v) for k, v in current_filters().items()},
                 'keyword': keyword_input.value or '', 'selected_ids': sorted(selected_ids),
                 'compare_ids': sorted(compare_ids)}, allow_web.value, chat_progress.put)
            items[:] = service.datasets_for_exploration(uid)
            by_id.clear()
            by_id.update({d['id']: d for d in items})
            chat_messages.append({'role': 'assistant', **result})
        except Exception as exc:
            chat_messages.append({'role': 'assistant', 'content': f'请求失败：{exc}'})
        finally:
            chat_busy = False
            update_chat_progress()
            chat_status.text = ''
            chat_input.enable()
            send_button.enable()
            render_chat()

    def show_comparison():
        chosen = [by_id[dataset_id] for dataset_id in compare_ids if dataset_id in by_id]
        if len(chosen) < 2:
            ui.notify('请至少选择 2 个数据集进行比较', type='warning')
            return
        with ui.dialog() as dialog, ui.card().classes('w-[min(1100px,96vw)] max-h-[90vh] overflow-auto gap-3'):
            with ui.row().classes('w-full items-center'):
                label('候选数据集比较', 'section-title flex-1')
                ui.button(icon='close', on_click=dialog.close).props('flat round dense')
            with ui.element('div').classes('discovery-compare-grid'):
                for item in chosen:
                    tags = dataset_tags(item)
                    _, risks = candidate_assessment(item, current_filters())
                    with ui.column().classes('surface p-3 gap-2 min-w-0'):
                        ui.link(item['name'], f"/details/{item['id']}", new_tab=True).classes('font-semibold no-underline')
                        label(f"L{item['level']} · {format_bytes(item['total_bytes'])} · {item['file_count']} 文件", 'tiny soft')
                        for key, title in (('training_stage', '阶段'), ('task_type', '任务'),
                                           ('language', '语言'), ('data_structure', '结构'),
                                           ('license', '许可证')):
                            label(f"{title}：{'、'.join(tags.get(key, [])) or '未知'}", 'text-xs')
                        label('待确认：' + ('；'.join(risks) if risks else '未发现元信息缺口'),
                              'tiny text-amber-700')
                        ui.button('加入待选', on_click=lambda d=item: add_from_compare(d['id'])).props(
                            'outline dense no-caps')
        dialog.open()

    def add_from_compare(dataset_id: int):
        if dataset_id not in selected_ids:
            toggle_selected(dataset_id)

    def save_group():
        if not selected_ids:
            return
        try:
            if group_mode.value == 'new' or not groups:
                group_id = service.create_group(uid, new_group_name.value or '',
                                                parent_select.value or None)
            else:
                group_id = group_select.value
                if not group_id:
                    raise ValueError('请选择 Group')
            saved, errors = 0, []
            for dataset_id in list(selected_ids):
                item = by_id.get(dataset_id)
                if not item:
                    continue
                try:
                    service.add_group_item(uid, int(group_id), item['path'], 'dataset')
                    selected_ids.remove(dataset_id)
                    saved += 1
                except (ValueError, PermissionError, OSError) as exc:
                    errors.append(f"{item['name']}：{exc}")
            groups[:] = service.groups(uid)
            group_select.options = {group['id']: group['name'] for group in groups}
            group_select.value = group_id
            parent_select.options = {0: '顶层', **{group['id']: group['name'] for group in groups}}
            group_mode.value = 'existing'
            switch_group_mode()
            refresh_membership()
            update_basket()
            render_results()
            ui.notify(f'已将 {saved} 个数据集加入 Group' + (f'；{len(errors)} 个失败' if errors else ''),
                      type='warning' if errors else 'positive')
            if errors:
                with ui.dialog() as dialog, ui.card().classes('w-[min(600px,92vw)] gap-2'):
                    label('未能加入的条目', 'section-title')
                    for error in errors:
                        label(error, 'text-xs')
                    ui.button('关闭', on_click=dialog.close).props('flat')
                dialog.open()
        except Exception as exc:
            ui.notify(str(exc), type='negative')

    def confirm_unregister(item: dict):
        with ui.dialog() as dialog, ui.card().classes('w-[min(600px,92vw)] gap-3'):
            label('取消注册并加入扫描黑名单？', 'section-title')
            label(item['path'], 'mono text-xs break-all')
            label('会移除该路径及其已注册子数据集的平台注册信息；不会删除或修改原磁盘文件。', 'text-sm soft')

            async def do_unregister():
                if not has_management_access():
                    ui.notify('仅使用管理密码登录的用户可操作', type='negative')
                    return
                try:
                    report = await asyncio.to_thread(service.unregister_and_blacklist, uid, [item['id']],
                                                     management_access=has_management_access())
                    dialog.close()
                    items[:] = service.datasets_for_exploration(uid)
                    by_id.clear()
                    by_id.update({entry['id']: entry for entry in items})
                    valid_ids = set(by_id)
                    selected_ids.intersection_update(valid_ids)
                    compare_ids.intersection_update(valid_ids)
                    render_results()
                    ui.notify(f"已取消注册 {report['unregistered']} 个数据集；原文件未改动", type='positive')
                except Exception as exc:
                    ui.notify(str(exc), type='negative')

            with ui.row().classes('w-full justify-end'):
                ui.button('取消', on_click=dialog.close).props('flat')
                ui.button('确认执行', on_click=do_unregister).props('color=negative')
        dialog.open()

    def render_results():
        nonlocal result_page
        compare_button.text = f'比较已选 ({len(compare_ids)})'
        compare_button.disable() if len(compare_ids) < 2 else compare_button.enable()
        filters = current_filters()
        matches = [item for item in items if matches_filters(item, filters, keyword_input.value or '')]
        if sort_select.value == 'size':
            matches.sort(key=lambda item: (-int(item['total_bytes'] or 0), item['name']))
        elif sort_select.value == 'name':
            matches.sort(key=lambda item: item['name'])
        else:
            matches.sort(key=lambda item: (
                -keyword_match_rank(item, keyword_input.value or ''),
                -sum(bool(set(dataset_tags(item).get(key, [])) & values) for key, values in filters.items()),
                -bool(item.get('metadata_updated_at')), -bool(item.get('readme_path')),
                item['name']))
        page_count = max(1, (len(matches) + result_page_size - 1) // result_page_size)
        result_page = min(result_page, page_count - 1)
        result_summary.text = f'{len(matches):,} 个候选数据集 · 第 {result_page + 1:,}/{page_count:,} 页'
        active_conditions.clear()
        with active_conditions:
            for key, values in filters.items():
                title = dimensions.get(key, {}).get('label', key)
                for value in sorted(values):
                    label(f'{title} · {value}', 'pill')
            if keyword_input.value:
                label(f'关键词 · {keyword_input.value}', 'pill')
        result_holder.clear()
        with result_holder:
            if not items:
                with ui.column().classes('surface empty-box w-full gap-2'):
                    label('尚无已注册的数据集。')
                    ui.button('前往数据集识别', icon='arrow_forward', on_click=lambda: ui.navigate.to(
                        '/registry', new_tab=True)).props('outline no-caps')
            elif not matches:
                with ui.column().classes('surface empty-box w-full gap-2'):
                    label('没有符合当前条件的数据集。')
                    ui.button('清空筛选', on_click=clear_filters).props('outline no-caps')
            start = result_page * result_page_size
            for item in matches[start:start + result_page_size]:
                tags = dataset_tags(item)
                reasons, risks = candidate_assessment(item, filters)
                with ui.column().classes('surface discovery-card w-full gap-2'):
                    with ui.row().classes('w-full items-start gap-2'):
                        ui.icon('dataset' if item['level'] == 1 else 'topic', size='21px').classes('text-blue-600 mt-1')
                        with ui.column().classes('flex-1 min-w-0 gap-0'):
                            ui.link(item['name'], f"/details/{item['id']}", new_tab=True).classes(
                                'text-base font-semibold text-slate-800 no-underline')
                            label(item['path'], 'mono soft path-clip w-full').tooltip(item['path'])
                        label(f"L{item['level']}", 'pill')
                    with ui.row().classes('w-full items-center gap-1 flex-wrap'):
                        for key in ('training_stage', 'task_type', 'domain', 'language', 'data_structure'):
                            for value in tags.get(key, [])[:2]:
                                label(value, 'pill')
                        label(f"{format_bytes(item['total_bytes'])} · {item['file_count']} 文件", 'tiny soft ml-auto')
                    if item['description']:
                        label(item['description'][:230] + ('…' if len(item['description']) > 230 else ''),
                              'text-xs text-slate-700 leading-5')
                    with ui.row().classes('w-full gap-1 items-start'):
                        ui.icon('check_circle_outline', size='15px').classes('text-emerald-600 mt-0.5')
                        label('；'.join(reasons[:3]), 'tiny text-emerald-800 flex-1')
                    if risks:
                        with ui.row().classes('w-full gap-1 items-start'):
                            ui.icon('info_outline', size='15px').classes('text-amber-600 mt-0.5')
                            label('待确认：' + '；'.join(risks[:3]), 'tiny text-amber-800 flex-1')
                    if group_membership.get(item['path']):
                        label('已在 Group：' + '、'.join(group_membership[item['path']][:3]),
                              'tiny text-blue-700')
                    with ui.row().classes('w-full items-center gap-1 flex-wrap border-t border-slate-100 pt-2'):
                        ui.button('看样本', icon='visibility', on_click=lambda d=item: show_sample(d)).props(
                            'flat dense no-caps size=sm')
                        ui.button('详情', icon='open_in_new', on_click=lambda d=item: ui.navigate.to(
                            f"/details/{d['id']}", new_tab=True)).props('flat dense no-caps size=sm')
                        if has_management_access():
                            ui.button('一键取消注册并加入黑名单', icon='block',
                                      on_click=lambda d=item: confirm_unregister(d)).props(
                                          'flat dense no-caps size=sm color=negative')
                        ui.button('取消比较' if item['id'] in compare_ids else '加入比较', icon='compare_arrows',
                                  on_click=lambda d=item: toggle_compare(d['id'])).props('flat dense no-caps size=sm')
                        ui.space()
                        ui.button('移出待选' if item['id'] in selected_ids else '加入待选',
                                  icon='remove_circle_outline' if item['id'] in selected_ids else 'add_circle_outline',
                                  on_click=lambda d=item: toggle_selected(d['id'])).props(
                            ('outline' if item['id'] in selected_ids else 'color=primary') + ' dense no-caps size=sm')
        more_holder.clear()
        with more_holder:
            if result_page > 0:
                ui.button('上一页', on_click=lambda: change_result_page(-1)).props('outline no-caps')
            if result_page + 1 < page_count:
                ui.button('下一页', on_click=lambda: change_result_page(1)).props('outline no-caps')

    def change_result_page(delta: int):
        nonlocal result_page
        result_page += delta
        render_results()

    def reset_result_page():
        nonlocal result_page
        result_page = 0
        render_results()

    stage_select.on_value_change(lambda _: reset_result_page())
    intent_input.on('keydown.enter', lambda _: apply_intent())
    keyword_input.on_value_change(lambda _: reset_result_page())
    sort_select.on_value_change(lambda _: reset_result_page())
    for control in facet_controls.values():
        control.on_value_change(lambda _: reset_result_page())
    group_mode.on_value_change(lambda _: switch_group_mode())
    send_button.on_click(send_chat)
    chat_input.on('keydown.enter', lambda event: send_chat()
                  if not getattr(event, 'args', {}).get('shiftKey') else None)
    switch_group_mode()
    update_basket()
    render_results()
    render_chat()
    ui.timer(0.3, update_chat_progress)
    ui.timer(0.05, setup_resizable_layout, once=True)
