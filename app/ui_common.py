from __future__ import annotations

import json
import time

from nicegui import app, ui

from .diagnostics import logger as diagnostic_logger
from .services import PlatformService


MANAGEMENT_ROUTES = {
    '/registry', '/quality-recognition', '/content-recognition', '/configuration', '/automation',
    '/user-management',
}


CSS = '''
:root { --bg:#f4f7fa; --surface:#fff; --ink:#17283b; --muted:#728398; --line:#e4eaf0; --blue:#2667dc; --navy:#12233a; --mint:#1b9b79; }
body { background:var(--bg); color:var(--ink); font-family:Inter,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; }
.nicegui-content { padding:0 !important; }
.layout-shell { width:100%; min-height:100vh; align-items:stretch; gap:0 !important; flex-wrap:nowrap !important; }
.app-sidebar { flex:0 0 220px; min-height:100vh; padding:23px 14px; background:var(--navy); color:#d4e0ed; position:sticky; top:0; align-self:flex-start; transition:flex-basis .2s ease,padding .2s ease; }
.app-sidebar.is-collapsed { flex-basis:58px; padding:14px 7px; }
.app-sidebar .sidebar-compact { display:none; }
.app-sidebar.is-collapsed .sidebar-expanded { display:none; }
.app-sidebar.is-collapsed .sidebar-compact { display:flex; }
.sidebar-toggle { color:#afc2d5; }
.sidebar-compact .q-btn { width:42px; height:38px; min-width:42px; color:#afc2d5; border-radius:8px; }
.sidebar-compact .q-btn.nav-active { color:#fff; background:#27466b; }
.sidebar-compact .q-btn:hover { background:#203b59; }
.sidebar-compact-divider { width:32px; height:1px; margin:5px auto; background:#48617c; }
.app-brand { font-size:20px; font-weight:780; letter-spacing:-.04em; color:white; }
.app-brand-sub { font-size:10px; color:#8096ad; letter-spacing:.11em; margin:0 0 32px 34px; }
.nav-caption { color:#738aa2; font-size:10px; letter-spacing:.1em; margin:16px 10px 6px; font-weight:700; }
.nav-item { width:100%; justify-content:flex-start; color:#afc2d5; border-radius:9px; }
.nav-item .q-btn__content { justify-content:flex-start; }
.nav-child { padding-left:23px; min-height:34px; font-size:12px; }
.nav-group { width:100%; color:#c9d8e8; border-radius:9px; margin:3px 0; }
.nav-group .q-item { min-height:38px; padding:4px 10px 4px 4px; }
.nav-group .q-item__section--avatar { min-width:36px; }
.nav-group .q-item__label { font-size:13px; font-weight:620; }
.nav-group .q-expansion-item__content { padding:2px 0 5px; }
.nav-group:hover { background:#203b59; }
.nav-active { color:#fff; background:#27466b; }
.nav-item:hover { background:#203b59; }
.nav-subitems { width:calc(100% - 20px); margin:2px 0 7px 20px; padding-left:6px; border-left:1px solid #48617c; }
.nav-subitems .nav-child { padding-left:9px; color:#c6d7e8; }
.nav-subitems .nav-child.nav-active { color:#fff; }
.app-main { flex:1; min-width:0; padding:24px clamp(20px,3vw,48px) 60px; }
.topbar { width:100%; justify-content:space-between; align-items:center; margin-bottom:20px; }
.mobile-menu { display:none; }
.page-title { font-size:28px; font-weight:760; line-height:1.2; letter-spacing:-.04em; }
.page-subtitle { color:var(--muted); font-size:13px; margin-top:5px; }
.surface { background:var(--surface); border:1px solid var(--line); border-radius:14px; box-shadow:0 4px 18px rgba(34,64,99,.025); }
.soft { color:var(--muted); }.tiny { font-size:11px; }.section-title { font-size:16px; font-weight:720; }
.dataset-markdown { line-height:1.7; overflow-wrap:anywhere; }
.dataset-markdown h1,.dataset-markdown h2,.dataset-markdown h3 { font-weight:700; color:var(--ink); margin:1.1em 0 .45em; line-height:1.35; }
.dataset-markdown h1 { font-size:1.35em; }.dataset-markdown h2 { font-size:1.2em; }.dataset-markdown h3 { font-size:1.08em; }
.dataset-markdown p { margin:.5em 0; }.dataset-markdown ul { list-style:disc; padding-left:1.5em; margin:.5em 0; }
.dataset-markdown ol { list-style:decimal; padding-left:1.5em; margin:.5em 0; }
.dataset-markdown li { margin:.2em 0; }.dataset-markdown blockquote { border-left:3px solid #cbd7e4; padding-left:1em; color:var(--muted); }
.dataset-markdown code { background:#f1f5f9; padding:.1em .3em; border-radius:4px; }
.pill { padding:4px 8px; border-radius:6px; background:#eaf1ff; color:#2a62bd; font-size:11px; font-weight:650; }
.good-pill { background:#e8f8f2; color:#118060; }.warn-pill { background:#fff5e7; color:#a36b16; }
.stat-grid { width:100%; display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:13px; }
.stat-card { padding:18px; min-height:120px; }.stat-value { font-size:27px; font-weight:740; letter-spacing:-.04em; }
.chart-grid { width:100%; display:grid; grid-template-columns:1fr 1fr; gap:14px; }.chart-box { padding:20px; min-height:270px; }
.dataset-list { width:100%; }.dataset-line { width:100%; padding:14px 18px; border-top:1px solid var(--line); align-items:center; gap:12px; }
.dataset-line:hover { background:#f8fbff; }.mono { font:11px ui-monospace,SFMono-Regular,Menlo,monospace; }
.explorer-main { height:100vh; min-height:620px; overflow:hidden; padding-bottom:14px; }
.explorer-toolbar { flex-shrink:0; min-height:44px; }
.facet-help-button { flex:none; width:23px; height:23px; min-width:23px; min-height:23px; color:#6285aa; }
.facet-help-button .q-icon { font-size:16px; }
.facet-help-tooltip { max-width:300px; padding:8px 10px; white-space:normal; font-size:11px; line-height:1.45; }
.facet-dimension-strip { display:flex; flex-wrap:nowrap !important; align-items:stretch; gap:8px; width:100%; min-width:0; overflow-x:auto; overflow-y:hidden; padding:1px 1px 7px; }
.facet-dimension-card { flex:0 0 220px; width:220px; min-width:220px; height:250px; min-height:0; overflow:hidden; background:#fff; }
.facet-dimension-title { flex:none; width:100%; padding-bottom:4px; border-bottom:1px solid #edf1f5; }
.facet-option-list { flex:1 1 0; min-height:0; overflow-x:hidden; overflow-y:auto; padding-right:3px; }
.facet-option-heading { position:sticky; top:0; z-index:1; background:#fff; padding-bottom:2px; border-bottom:1px solid #edf1f5; }
.facet-option-heading-cell { width:23px; flex:0 0 23px; text-align:center; font-size:11px; font-weight:700; color:#71849a; }
.facet-option-row { min-height:23px; }
.facet-option-row:hover { background:#f5f9ff; }
.facet-option-toggle { width:23px; min-width:23px; flex:0 0 23px; min-height:22px; }
.facet-option-toggle .q-checkbox__inner { flex:none; }
.facet-option-value { min-width:0; padding:3px 0 2px 2px; white-space:normal; overflow-wrap:anywhere; word-break:break-word; line-height:1.3; font-size:11px; }
.facet-actions { flex:none; min-height:32px; padding-top:2px; border-top:1px solid #edf1f5; background:#fff; }
.explorer-splitter { width:100%; flex:1 1 0; min-height:0; border:1px solid var(--line); border-radius:12px; background:white; overflow:hidden; }
.explorer-splitter .q-splitter__before, .explorer-splitter .q-splitter__after { height:100%; overflow:hidden; }
.explorer-pane { height:100%; min-height:0; overflow-y:auto; overflow-x:hidden; }
.explorer-right { min-width:0; overflow:hidden; position:relative; }
.explorer-detail-wrap { position:relative; flex:1 1 0; min-width:0; height:100%; }
.detail-panel.has-detail-nav { padding-left:50px; }
.detail-quick-nav { position:absolute; top:78px; left:6px; z-index:5; width:32px; padding:3px; border:1px solid var(--line); border-radius:9px; background:rgba(255,255,255,.96); box-shadow:0 2px 9px rgba(34,64,99,.1); }
.detail-quick-button { width:25px; height:25px; min-width:25px; min-height:25px; color:#4b78ad; }
.detail-quick-button .q-icon { font-size:15px; }
.tree-panel { min-width:0; padding:8px 7px; }.detail-panel { min-width:0; padding:14px 18px; }
.ai-chat-panel { flex:0 0 min(390px,42%); min-width:300px; padding:14px; border-left:1px solid var(--line); background:#fbfdff; overflow:hidden; }
.ai-chat-messages { flex:1 1 0; min-height:140px; overflow-y:auto; padding:4px 2px; }
.ai-chat-empty { padding:18px 12px; border:1px dashed #ced9e5; border-radius:10px; background:white; }
.ai-chat-message { width:92%; gap:3px; padding:9px 11px; border-radius:10px; overflow-wrap:anywhere; }
.ai-chat-user { align-self:flex-end; background:#e8f0ff; color:#1c477f; }
.ai-chat-assistant { align-self:flex-start; background:white; border:1px solid var(--line); }
.discovery-chat { position:relative; }
.sql-explore-layout { flex-wrap:nowrap !important; }
.sql-explore-sidebar { flex:0 0 310px; width:310px; min-width:0; height:calc(100dvh - 220px); min-height:420px; overflow-y:auto; overscroll-behavior:contain; padding-right:3px; }
.sql-explore-main { flex:1 1 0; min-width:0; }
.sql-recent-scroll { max-height:190px; overflow-y:auto; }
.sql-preview-scroll { max-height:370px; overflow-y:auto; overflow-x:hidden; }
.sql-search-menu { width:min(680px,calc(100vw - 24px)); max-width:calc(100vw - 24px); max-height:min(420px,60dvh); overflow-y:auto; }
.sql-search-result { min-height:0; padding:8px 12px; border-radius:0; }
.sql-search-result .q-btn__content { display:block; width:100%; min-width:0; white-space:normal; text-align:left; }
.sql-examples-dialog { width:min(920px,92vw) !important; max-width:92vw !important; height:min(760px,82vh); }
.sql-examples-content { font-size:13px; line-height:1.6; }
.sql-examples-content h1 { font-size:20px; font-weight:700; margin:0 0 12px; }
.sql-examples-content h2 { font-size:15px; font-weight:700; margin:20px 0 8px; }
.sql-examples-content pre { max-width:100%; overflow-x:auto; border-radius:8px; }
.sql-explore-grid { display:grid; grid-template-columns:minmax(0,1fr); gap:10px; align-items:start; max-height:min(65dvh,760px); min-height:80px; overflow-y:auto; overscroll-behavior:contain; padding-right:6px; }
.sql-latest-result { border-color:#6b9ce9 !important; animation:sql-result-arrive 1.6s ease-out; }
@keyframes sql-result-arrive { 0% { background:#dbeafe; box-shadow:0 0 0 6px #bfdbfe; transform:translateY(8px); } 100% { background:#fbfdff; box-shadow:none; transform:none; } }
@media (max-width:900px) { .sql-explore-layout { flex-wrap:wrap !important; } .sql-explore-sidebar,.sql-explore-main { flex:1 1 100%; width:100%; } .sql-explore-sidebar { height:auto; min-height:0; max-height:65dvh; } }
.sql-recent-name { min-width:0; max-width:100%; }
.sql-recent-name .q-btn__content { min-width:0; flex-wrap:nowrap; justify-content:flex-start; overflow:hidden; }
.sql-recent-name .q-btn__content .block { min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; text-align:left; }
.sql-explore-entry { border:1px solid var(--line); border-radius:9px; background:#fbfdff; }
.sql-explore-entry .q-expansion-item__content { padding:8px 12px; max-height:420px; overflow:auto; }
.lineage-view { flex:1 1 0; min-height:0; overflow-y:auto; }
.lineage-workspace { min-height:410px; }
.lineage-canvas { border:1px solid var(--line); border-radius:11px; background:#fafcff; overflow:hidden; }
.lineage-graph-scroll { flex:1 1 0; min-height:315px; overflow:auto; background-image:radial-gradient(#dae4ef 1px,transparent 1px); background-size:17px 17px; }
.lineage-graph { min-width:1120px; min-height:315px; padding:20px 16px; }
.lineage-inspector { flex:0 0 250px; min-width:0; padding:16px; border:1px solid var(--line); border-radius:11px; background:white; }
.lineage-empty { min-height:380px; align-items:center; justify-content:center; border:1px dashed #cbd7e4; border-radius:11px; background:#fafcff; padding:24px; }
.lineage-llm-toggle .q-checkbox__label { font-size:11px; color:#8190a1; }
.lineage-llm-toggle .q-checkbox__inner { font-size:30px; }
.lineage-llm-group .q-field__label,.lineage-llm-group .q-field__native { font-size:11px; }
.lineage-table-wrap { overflow-x:auto; border:1px solid var(--line); border-radius:9px; }
.lineage-table { width:100%; min-width:890px; border-collapse:collapse; table-layout:fixed; }
.lineage-table th { position:relative; height:34px; padding:6px 10px; text-align:left; background:#f3f7fc; color:#52677e; font-size:11px; font-weight:700; border-bottom:1px solid var(--line); }
.lineage-table td { height:34px; padding:3px 10px; border-bottom:1px solid #edf1f5; vertical-align:middle; overflow:hidden; }
.lineage-table tr:last-child td { border-bottom:0; }
.lineage-table tr:hover td { background:#f8fbff; }
.lineage-col-resizer { position:absolute; top:0; right:0; width:7px; height:100%; cursor:col-resize; touch-action:none; border-right:1px solid #d6e2ee; }
.lineage-col-resizer:hover { border-right:2px solid #4b83d2; }
.lineage-group-row td { background:#edf4fc; }
.lineage-group-row:hover td { background:#e6f0fb !important; }
.lineage-node-row td:nth-child(3) { border-left:2px solid #d8e5f5; }
.lineage-context-row td { color:#70849a; background:#fbfdff; }
.lineage-ellipsis { display:block; min-width:0; max-width:100%; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.lineage-fold { color:#6b829b; flex:none; }
.lineage-leaf { margin:0 4px; color:#bdcada; flex:none; }
.tree-section { border-top:1px solid var(--line); margin-top:7px; padding-top:7px; }
.tree-row { width:100%; justify-content:flex-start; text-align:left; padding:0 4px; min-height:25px; border-radius:6px; color:#435a72; }
.tree-row:hover { background:#edf4ff; }.tree-row .q-btn__content { justify-content:flex-start; flex-wrap:nowrap; }
.tree-panel .q-expansion-item__container > .q-item { min-height:26px; padding:1px 3px; }
.tree-panel .q-expansion-item__content { padding-left:9px; }
.tree-panel .nicegui-expansion-content { padding:0; gap:0; }
.tree-panel .q-item__section--avatar { min-width:26px; }
.tree-panel .q-item__section--side { padding-left:4px; }
.tree-panel .q-btn--dense { min-height:24px; }
.dataset-tree-expansion .q-item__section--side { min-width:0; padding:0 4px 0 2px; }
.dataset-tree-expansion .q-expansion-item__toggle-icon { font-size:18px; }
.raw-tree-expansion .q-item__section--side { min-width:0; padding:0 4px 0 2px; }
.raw-tree-expansion .q-expansion-item__toggle-icon { font-size:18px; }
.dataset-tree-header { gap:2px; }
.dataset-tree-leaf { flex-wrap:nowrap !important; min-width:0; }
.dataset-tree-node-leaf { padding-right:49px; }
.dataset-tree-leaf > .q-icon { flex:none; }
.dataset-tree-label { display:inline-flex; align-items:center; flex:1 1 0; width:0; min-width:0; gap:5px; }
.dataset-tree-label .q-btn,.dataset-tree-name { flex:1 1 auto; min-width:0; }
.dataset-tree-badges { display:inline-flex; align-items:center; flex:none; gap:4px; white-space:nowrap; }
.dataset-tree-level { display:inline-flex; flex:none; align-items:center; justify-content:center; min-width:18px; height:15px; padding:0 2px; border-radius:3px; background:#e9f2ff; color:#3169ad; font:700 9px/1 ui-monospace,SFMono-Regular,Menlo,monospace; }
.dataset-tree-size { display:inline-flex; align-items:center; width:38px; flex:none; color:#70859a; white-space:nowrap; }
.dataset-tree-size .nicegui-label { font:6px/1 ui-monospace,SFMono-Regular,Menlo,monospace; white-space:nowrap; }
.dataset-tree-eye { flex:none; width:20px; height:20px; min-width:20px; min-height:20px; color:#5c9bd7; }
.dataset-tree-eye .q-icon { font-size:15px; }
.detail-header { padding-bottom:9px; border-bottom:1px solid var(--line); }
.detail-title-line { flex-wrap:wrap; column-gap:6px; row-gap:4px; }
.detail-title-line > .nicegui-label.font-bold { max-width:min(100%, 440px); }
.detail-tag-list { flex:1 1 220px; min-width:0; max-height:86px; overflow-y:auto; gap:3px; align-items:center; }
.detail-tag-badge { display:inline-block; max-width:220px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; padding:2px 6px; border:1px solid #d8e5f7; border-radius:5px; background:#f2f7ff; color:#3767a3; font-size:10px; line-height:1.3; }
.detail-actions { gap:5px; align-items:center; flex-wrap:wrap; }
.detail-actions .q-btn { min-height:30px; font-size:11px; }
.path-clip { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; max-width:100%; }
.record-card { width:100%; background:#f8fafc; border:1px solid var(--line); border-radius:9px; padding:10px 12px; }
.record-code { width:100%; background:#122438; color:#d9e9f9; border-radius:8px; padding:14px; max-height:320px; overflow:auto; font:11px/1.55 ui-monospace,SFMono-Regular,monospace; white-space:pre-wrap; overflow-wrap:anywhere; }
.record-code pre, .record-code code { white-space:inherit; overflow-wrap:inherit; }
.record-code.raw-no-wrap { white-space:pre; overflow-wrap:normal; }
.text-preview-editor { width:100%; min-width:0; height:min(620px,65vh); min-height:320px; border:1px solid var(--line); border-radius:9px; overflow:hidden; }
.pdf-preview-frame { display:block; width:100%; min-width:0; height:min(760px,72vh); min-height:420px; border:1px solid var(--line); border-radius:9px; background:#f5f7fa; }
.text-preview-editor .cm-editor { height:100%; font-size:12px; }
.text-preview-editor .cm-scroller { overflow:auto; }
.text-preview-editor .cm-gutters { background:#f6f8fb; border-right:1px solid var(--line); }
.text-preview-toolbar { width:100%; align-items:center; gap:10px; padding:5px 8px; border:1px solid var(--line); border-radius:9px; background:#f8fafc; }
.text-preview-toolbar .q-toggle__label { font-size:11px; color:#52677e; }
.discovery-main { height:100vh; min-height:0; overflow:hidden; padding:18px clamp(14px,2vw,30px) 14px; }
.discovery-hero { flex-shrink:0; padding:16px 18px; background:linear-gradient(115deg,#fff 55%,#f0f6ff); }
.discovery-layout { display:grid; flex:1 1 0; min-height:0; overflow:hidden; grid-template-areas:'left grip-left middle grip-right chat'; grid-template-columns:var(--discovery-left-width,220px) 8px minmax(320px,1fr) 8px var(--discovery-right-width,300px); column-gap:5px; align-items:stretch; }
.discovery-left { grid-area:left; height:100%; min-height:0; overflow-y:auto; overscroll-behavior:contain; }
.discovery-results { grid-area:middle; height:100%; min-height:0; overflow-y:auto; overscroll-behavior:contain; }
.discovery-chat { grid-area:chat; height:100%; min-height:0; overflow-y:auto; overscroll-behavior:contain; }
.discovery-resize-left { grid-area:grip-left; }
.discovery-resize-right { grid-area:grip-right; }
.discovery-resize-handle { align-self:stretch; position:relative; cursor:col-resize; touch-action:none; border-radius:8px; }
.discovery-resize-handle::after { content:''; position:absolute; top:calc(50% - 23px); display:block; width:4px; height:46px; margin:0 2px; border-radius:8px; background:#c5d2e2; box-shadow:0 0 0 3px #edf2f8; }
.discovery-resize-handle:hover::after,.discovery-resizing .discovery-resize-handle::after { background:#4d86dc; box-shadow:0 0 0 4px #e0ecff; }
.discovery-resizing { user-select:none; }
.discovery-filters,.discovery-basket { padding:14px; }
.discovery-results-toolbar { position:sticky; top:0; z-index:2; padding:9px 0; background:var(--bg); }
.discovery-chat { padding:16px; background:#fbfdff; }
.discovery-chat-messages { flex:1 1 0; min-height:140px; }
.discovery-card { padding:14px 16px; }
.discovery-card:hover { border-color:#c6d6ef; box-shadow:0 8px 24px rgba(34,64,99,.07); }
.discovery-basket-items { max-height:330px; overflow-y:auto; }
.discovery-basket-row { border-bottom:1px solid var(--line); padding:5px 0; }
.discovery-compare-grid { display:grid; grid-template-columns:repeat(4,minmax(180px,1fr)); gap:10px; width:100%; }
.empty-box { padding:42px 20px; color:#8fa0b0; text-align:center; }
.auth-shell { min-height:100vh; display:grid; place-items:center; background:radial-gradient(circle at 25% 20%,#d9eaff,#f4f7fa 46%); }
.auth-card { width:min(430px,calc(100vw - 28px)); padding:30px; }
@media(max-width:1050px){.app-sidebar{flex-basis:190px}.stat-grid{grid-template-columns:1fr 1fr}.chart-grid{grid-template-columns:1fr}}
@media(max-width:1050px){.app-sidebar.is-collapsed{flex-basis:58px}}
@media(max-width:900px){.ai-chat-panel{position:absolute;right:0;top:0;bottom:0;width:min(390px,92%);max-width:92%;z-index:5;box-shadow:-8px 0 24px rgba(34,64,99,.12)}}
@media(max-width:1100px){.lineage-workspace{flex-direction:column}.lineage-inspector{flex-basis:auto;width:100%}}
@media(max-width:1100px){.discovery-layout{grid-template-areas:'left middle' 'chat chat';grid-template-columns:minmax(190px,220px) minmax(320px,1fr);grid-template-rows:minmax(0,1fr) minmax(260px,40%);gap:12px}.discovery-resize-handle{display:none}}
@media(max-width:780px){.discovery-main{height:auto;min-height:100vh;overflow:visible}.discovery-layout{flex:none;overflow:visible;grid-template-areas:'left' 'middle' 'chat';grid-template-columns:1fr;grid-template-rows:auto;gap:12px}.discovery-left,.discovery-results,.discovery-chat{height:auto;overflow:visible}.discovery-chat{height:460px}.discovery-compare-grid{grid-template-columns:repeat(2,minmax(180px,1fr))}}
@media(max-width:720px){.app-sidebar{display:none}.mobile-menu{display:inline-flex}.app-main{padding:18px 13px 36px}.explorer-main{padding-bottom:10px}.page-title{font-size:23px}.stat-card{padding:13px;min-height:100px}.stat-value{font-size:22px}}
'''

LINEAGE_RESIZE_SCRIPT = '''<script>
window.__atlasLineageResize = true;
document.addEventListener('pointerdown', event => {
  const handle = event.target.closest('.lineage-col-resizer');
  if (!handle) return;
  const th = handle.closest('th');
  const table = th?.closest('table');
  const col = table?.querySelectorAll('colgroup col')[th.cellIndex];
  if (!col) return;
  event.preventDefault();
  const origin = event.clientX;
  const width = col.getBoundingClientRect().width;
  const tableWidth = table.getBoundingClientRect().width;
  const move = e => {
    const delta = Math.max(90, width + e.clientX - origin) - width;
    col.style.width = `${width + delta}px`;
    table.style.width = `${tableWidth + delta}px`;
  };
  const stop = () => {
    document.removeEventListener('pointermove', move);
    document.removeEventListener('pointerup', stop);
  };
  document.addEventListener('pointermove', move);
  document.addEventListener('pointerup', stop);
});
</script>'''

NAV_KEEPALIVE_SCRIPT = '''<script>
(() => {
  const routes = new Set(['/dashboard', '/directory', '/datasets', '/sql-exploration',
    '/details', '/comparison',
    '/details/current', '/registry', '/quality-recognition', '/content-recognition',
    '/configuration', '/automation', '/user-management']);
  const routeKey = path => /^\\/details\\/\\d+$/.test(path) ? '/details/current' : path;
  if (window.parent !== window) {
    window.atlasNavigate = path => window.parent.postMessage({type: 'atlas:navigate', path}, location.origin);
    return;
  }
  const initialRoute = routeKey(location.pathname);
  const pages = new Map([[initialRoute, {url: location.pathname + location.search, frame: null, ready: true}]]);
  let activeRoute = initialRoute;
  let pending = null;
  let retryTarget = null;
  const navTrace = (page, stage) => {
    if (!page?.trace) return;
    const elapsed = Math.round(performance.now() - page.trace.started);
    fetch('/api/navigation-timing', {method: 'POST', credentials: 'same-origin',
      headers: {'Content-Type': 'application/json'}, keepalive: true,
      body: JSON.stringify({id: page.trace.id, route: page.url, stage, elapsed_ms: elapsed})
    }).catch(() => {});
  };
  const initialize = () => {
    const host = document.createElement('div');
    host.id = 'atlas-page-cache';
    Object.assign(host.style, {position: 'fixed', inset: '0', zIndex: '9999',
      background: '#f4f7fa', display: 'none'});
    document.body.appendChild(host);

    const notice = document.createElement('div');
    notice.id = 'atlas-page-loading';
    Object.assign(notice.style, {position: 'fixed', top: '16px', right: '18px', zIndex: '10001',
      display: 'none', alignItems: 'center', gap: '8px', padding: '8px',
      borderRadius: '50%', background: '#fff', color: '#2667dc',
      boxShadow: '0 4px 18px #12233a33', fontSize: '13px'});
    const spinner = document.createElement('span');
    Object.assign(spinner.style, {display: 'block', width: '18px', height: '18px',
      border: '2px solid #d9e7fb', borderTopColor: '#2667dc', borderRadius: '50%',
      animation: 'atlas-page-spin .7s linear infinite'});
    const spinnerStyle = document.createElement('style');
    spinnerStyle.textContent = '@keyframes atlas-page-spin { to { transform: rotate(360deg); } }';
    document.head.appendChild(spinnerStyle);
    const noticeText = document.createElement('span');
    notice.setAttribute('role', 'status');
    notice.setAttribute('aria-label', '页面加载中');
    const retry = document.createElement('button');
    retry.textContent = '重试';
    Object.assign(retry.style, {display: 'none', marginLeft: '10px', border: '0',
      background: 'transparent', color: '#2667dc', cursor: 'pointer'});
    notice.append(spinner, noticeText, retry);
    document.body.appendChild(notice);

    const clearPending = () => {
      if (pending?.timeout) clearTimeout(pending.timeout);
      pending = null;
      retryTarget = null;
      notice.style.display = 'none';
      retry.style.display = 'none';
    };
    const activate = (path, page, addHistory) => {
      if (page.trace) {
        navTrace(page, 'activated');
        page.trace = null;
      }
      for (const item of pages.values()) {
        if (item.frame) item.frame.style.display = item === page ? 'block' : 'none';
      }
      host.style.display = page.frame ? 'block' : 'none';
      activeRoute = path;
      if (addHistory) history.pushState({atlasRoute: path}, '', page.url);
      clearPending();
    };

    const show = (path, addHistory) => {
      if (!routes.has(path)) { location.assign(path); return; }
      if (path === activeRoute) { clearPending(); return; }
      clearPending();
      let page = pages.get(path);
      let startLoad = false;
      if (!page) {
        const frame = document.createElement('iframe');
        frame.title = '数阁平台 ' + path;
        Object.assign(frame.style, {width: '100%', height: '100%', border: '0', display: 'none'});
        page = {url: path, frame, ready: false, failed: false};
        frame.addEventListener('load', () => navTrace(page, 'iframe_load'));
        pages.set(path, page);
        host.appendChild(frame);
        startLoad = true;
      }
      if (page.ready) {
        activate(path, page, addHistory);
        return;
      }
      if (page.failed) {
        page.failed = false;
        startLoad = true;
      }
      if (startLoad) {
        page.trace = {id: (crypto.randomUUID?.() || String(Date.now()) + Math.random()),
          started: performance.now()};
        navTrace(page, 'start');
      }
      noticeText.textContent = '';
      spinner.style.display = 'block';
      notice.style.borderRadius = '50%';
      notice.style.padding = '8px';
      notice.setAttribute('aria-label', '页面加载中');
      notice.style.display = 'flex';
      pending = {path, page, addHistory, timeout: setTimeout(() => {
        if (!pending || pending.page !== page) return;
        page.failed = true;
        navTrace(page, 'timeout');
        spinner.style.display = 'none';
        notice.style.borderRadius = '9px';
        notice.style.padding = '9px 12px';
        notice.setAttribute('aria-label', '页面加载超时');
        noticeText.textContent = '页面加载超时，原页面已保留。';
        retry.style.display = 'inline';
        clearTimeout(pending.timeout);
        retryTarget = {path, addHistory};
        pending = null;
      }, 30000)};
      if (startLoad) page.frame.src = path;
    };
    retry.addEventListener('click', () => {
      if (!retryTarget) return;
      const {path, addHistory} = retryTarget;
      show(path, addHistory);
    });
    window.atlasNavigate = path => show(path, true);
    window.addEventListener('message', event => {
      if (event.origin !== location.origin) return;
      const sourcePage = [...pages.values()].find(page => page.frame?.contentWindow === event.source);
      if (!sourcePage) return;
      if (event.data?.type === 'atlas:ready') {
        sourcePage.ready = true;
        sourcePage.failed = false;
        navTrace(sourcePage, 'client_ready');
        if (pending?.page === sourcePage) activate(pending.path, sourcePage, pending.addHistory);
      } else if (event.data?.type === 'atlas:navigate') {
        show(event.data.path, true);
      }
    });
    window.addEventListener('popstate', () => show(routeKey(location.pathname), false));
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', initialize, {once: true});
  else initialize();
})();
</script>'''


def label(text: str, classes: str = ''):
    return ui.label(text).classes(classes)


def format_bytes(size: int | None) -> str:
    number = float(size or 0)
    for unit in ('B', 'KB', 'MB', 'GB', 'TB', 'PB'):
        if number < 1024 or unit == 'PB':
            return f'{number:.1f} {unit}' if unit != 'B' else f'{int(number)} B'
        number /= 1024
    return '0 B'


def current_user(service: PlatformService) -> dict | None:
    user_id = app.storage.user.get('user_id')
    if not user_id:
        return None
    row = service.db.one('SELECT id,username,auth_version FROM users WHERE id=?', (user_id,))
    if not row or app.storage.user.get('auth_version') != row['auth_version']:
        app.storage.user.clear()
        return None
    return dict(row) if row else None


def has_management_access() -> bool:
    return app.storage.user.get('management_access') is True


def shell(service: PlatformService, active: str, title: str, subtitle: str):
    user = current_user(service)
    if not user:
        ui.navigate.to('/')
        return None, None
    can_manage = has_management_access()
    if active in MANAGEMENT_ROUTES and not can_manage:
        ui.navigate.to('/dashboard')
        return None, None
    client = ui.context.client
    created_at = time.monotonic()
    diagnostic_logger.info('页面创建 client=%s route=%s user=%s', client.id, active, user['id'])
    client.on_connect(lambda: diagnostic_logger.info(
        '页面连接 client=%s route=%s user=%s shell_to_connect_ms=%d',
        client.id, active, user['id'], round((time.monotonic() - created_at) * 1000)))
    async def signal_page_ready():
        if not client.is_deleted:
            await client.run_javascript(
                "if (window.parent !== window) "
                "window.parent.postMessage({type: 'atlas:ready'}, location.origin)",
                timeout=10)
    client.on_connect(signal_page_ready)
    client.on_disconnect(lambda: diagnostic_logger.warning(
        '页面断开事件 client=%s route=%s user=%s connected=%s',
        client.id, active, user['id'], client.has_socket_connection))
    client.on_delete(lambda: diagnostic_logger.warning(
        '页面客户端删除 client=%s route=%s user=%s', client.id, active, user['id']))
    ui.page_title(f'{title} · 数阁平台')
    ui.add_css(CSS)
    ui.add_head_html(LINEAGE_RESIZE_SCRIPT)
    ui.add_head_html(NAV_KEEPALIVE_SCRIPT)
    ui.add_head_html('''<script>
document.addEventListener('DOMContentLoaded', () => {
  if (localStorage.getItem('atlas-sidebar-collapsed') === '1')
    document.querySelector('.app-sidebar')?.classList.add('is-collapsed');
});
window.atlasToggleSidebar = () => {
  const sidebar = document.querySelector('.app-sidebar');
  if (!sidebar) return;
  const collapsed = sidebar.classList.toggle('is-collapsed');
  localStorage.setItem('atlas-sidebar-collapsed', collapsed ? '1' : '0');
};
</script>''')

    def navigate_cached(path: str):
        ui.run_javascript(f'window.atlasNavigate({json.dumps(path)})')

    def nav_button(title: str, path: str, icon: str, *, child: bool = False, enabled: bool = True):
        button = ui.button(title, icon=icon, on_click=lambda p=path: navigate_cached(p)).props(
            'flat no-caps dense').classes(
            'nav-item ' + ('nav-child ' if child else '') + ('nav-active' if active == path else ''))
        if not enabled:
            button.props('disable').classes('opacity-45').tooltip('登录时需输入正确的管理密码')
        return button

    with ui.row().classes('layout-shell'):
        with ui.column().classes('app-sidebar gap-0'):
            with ui.column().classes('sidebar-compact items-center gap-1 w-full'):
                ui.button(icon='menu_open', on_click=lambda: ui.run_javascript('window.atlasToggleSidebar()')).props(
                    'flat dense').tooltip('展开导航')
                for name, path, icon in (
                    ('数据总览', '/dashboard', 'space_dashboard'),
                    ('数据集探索', '/datasets', 'account_tree'),
                    ('目录探索', '/directory', 'folder_open'),
                    ('SQL 探查', '/sql-exploration', 'terminal'),
                    ('数据集列表', '/details', 'dataset'),
                    ('数据集详情', '/details/current', 'description'),
                    ('数据集对比', '/comparison', 'compare_arrows'),
                ):
                    ui.button(icon=icon, on_click=lambda p=path: navigate_cached(p)).props(
                        'flat dense').classes('nav-active' if active == path else '').tooltip(name)
                ui.element('div').classes('sidebar-compact-divider')
                for name, path, icon in (
                    ('数据集识别', '/registry', 'app_registration'),
                    ('质量识别', '/quality-recognition', 'fact_check'),
                    ('内容识别', '/content-recognition', 'manage_search'),
                    ('配置', '/configuration', 'settings'),
                    ('用户管理', '/user-management', 'manage_accounts'),
                ):
                    button = ui.button(icon=icon, on_click=lambda p=path: navigate_cached(p)).props(
                        'flat dense').classes('nav-active' if active == path else '').tooltip(name)
                    if not can_manage:
                        button.props('disable').classes('opacity-45')
            with ui.column().classes('sidebar-expanded gap-0 w-full'):
                with ui.row().classes('items-center justify-between w-full'):
                    with ui.row().classes('items-center gap-2'):
                        ui.icon('dataset').classes('text-2xl text-blue-300')
                        label('数阁平台', 'app-brand')
                    ui.button(icon='menu_open', on_click=lambda: ui.run_javascript('window.atlasToggleSidebar()')).props(
                        'flat round dense').classes('sidebar-toggle').tooltip('收起导航')
                label('DATASET OBSERVATORY', 'app-brand-sub')
                label('导航', 'nav-caption')
                nav_button('数据总览', '/dashboard', 'space_dashboard')
                with ui.expansion('数据探查', icon='travel_explore', value=True).classes('nav-group'):
                    nav_button('数据集探索', '/datasets', 'account_tree', child=True)
                    nav_button('目录探索', '/directory', 'folder_open', child=True)
                    nav_button('SQL 探查', '/sql-exploration', 'terminal', child=True)
                nav_button('数据集列表', '/details', 'dataset')
                with ui.column().classes('nav-subitems gap-0'):
                    nav_button('数据集详情', '/details/current', 'description', child=True)
                nav_button('数据集对比', '/comparison', 'compare_arrows')
                operations = ui.expansion('运维管理', icon='settings_suggest', value=can_manage).classes('nav-group')
                if not can_manage:
                    operations.props('disable').classes('opacity-45').tooltip('登录时需输入正确的管理密码')
                with operations:
                    nav_button('数据集识别', '/registry', 'app_registration', child=True, enabled=can_manage)
                    nav_button('质量识别', '/quality-recognition', 'fact_check', child=True, enabled=can_manage)
                    nav_button('内容识别', '/content-recognition', 'manage_search', child=True, enabled=can_manage)
                    nav_button('配置', '/configuration', 'settings', child=True, enabled=can_manage)
                    nav_button('用户管理', '/user-management', 'manage_accounts', child=True, enabled=can_manage)
                with ui.column().classes('w-full p-3 rounded-xl bg-[#1b3553] gap-1 mt-8'):
                    label(f"用户 · {user['username']}", 'text-xs text-white font-semibold')
                    label('目录和标注仅对当前账号有效', 'text-[10px] text-slate-400')
        with ui.column().classes('app-main gap-0') as main:
            with ui.row().classes('topbar'):
                with ui.row().classes('items-center gap-1'):
                    with ui.dialog() as mobile_dialog, ui.card().classes('w-[min(330px,90vw)] p-4 gap-1'):
                        label('导航', 'section-title mb-2')
                        for name, path in (
                            ('数据总览', '/dashboard'), ('数据集探索', '/datasets'),
                            ('目录探索', '/directory'), ('SQL 探查', '/sql-exploration'),
                            ('数据集列表', '/details'),
                            ('数据集详情', '/details/current'),
                            ('数据集对比', '/comparison'),
                            ('数据集识别', '/registry'), ('质量识别', '/quality-recognition'),
                            ('内容识别', '/content-recognition'),
                            ('配置', '/configuration'),
                            ('用户管理', '/user-management'),
                        ):
                            button = ui.button(name, on_click=lambda p=path: navigate_cached(p)).props(
                                'flat no-caps').classes(
                                'w-full justify-start ' + ('pl-7' if path == '/details/current' else ''))
                            if path in MANAGEMENT_ROUTES and not can_manage:
                                button.props('disable').classes('opacity-45').tooltip(
                                    '登录时需输入正确的管理密码')
                    ui.button(icon='menu', on_click=mobile_dialog.open).props('flat round dense').classes('mobile-menu')
                    label('数阁平台  /  ' + title, 'soft text-xs')
                with ui.row().classes('items-center gap-2'):
                    label(user['username'], 'pill')
                    ui.button('退出', icon='logout', on_click=lambda: logout()).props('flat no-caps size=sm')
            with ui.row().classes('w-full items-center justify-between'):
                label(title, 'page-title')
                if active == '/registry':
                    ui.button('自动化', icon='schedule', on_click=lambda: ui.navigate.to('/automation', new_tab=True)).props(
                        'flat dense no-caps').tooltip('配置自动扫描与元数据生成')
            label(subtitle, 'page-subtitle')
    return user, main


def logout():
    app.storage.user.clear()
    # Leave the whole cached workspace, including any pages kept in hidden frames.
    ui.run_javascript("window.top.location.assign('/')")


def auth_page(service: PlatformService):
    ui.page_title('登录 · 数阁平台')
    ui.add_css(CSS)
    if current_user(service):
        ui.navigate.to('/dashboard')
        return
    with ui.element('div').classes('auth-shell w-full'):
        with ui.column().classes('surface auth-card gap-3'):
            with ui.row().classes('items-center gap-2'):
                ui.icon('dataset', size='31px').classes('text-blue-700')
                label('数阁平台', 'text-2xl font-bold')
            label('登录后探查你的数据集目录', 'soft text-sm mb-4')
            username = ui.input('用户名').props('outlined dense').classes('w-full')
            password = ui.input('密码', password=True, password_toggle_button=True).props('outlined dense').classes('w-full')
            management_password = ui.input(
                '管理密码（可选）', password=True, password_toggle_button=True,
            ).props('outlined dense').classes('w-full')
            mode = None if service.config.login_only else ui.toggle(['登录', '注册'], value='登录').classes('w-full')
            message = label('', 'text-xs text-red-600')

            def submit():
                try:
                    if mode is not None and mode.value == '注册':
                        user_id = service.register(username.value or '', password.value or '')
                    else:
                        user_id = service.login(username.value or '', password.value or '')
                        if not user_id:
                            raise ValueError('用户名或密码不正确')
                    app.storage.user['user_id'] = user_id
                    app.storage.user['auth_version'] = service.db.one(
                        'SELECT auth_version FROM users WHERE id=?', (user_id,))['auth_version']
                    app.storage.user['management_access'] = service.verify_management_password(
                        management_password.value or '')
                    ui.navigate.to('/dashboard')
                except ValueError as exc:
                    message.text = str(exc)

            ui.button('进入平台', on_click=submit).props('color=primary no-caps').classes('w-full mt-2')
            if service.config.login_only:
                label('仅开放已有账号登录。', 'tiny soft')
            else:
                label('首次使用请选择“注册”；密码会经过 PBKDF2 加盐哈希保存。', 'tiny soft')
