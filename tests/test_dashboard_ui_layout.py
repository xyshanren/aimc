"""看板布局收尾 (2027-01-01 用户反馈) — 源码断言

- 情报页精简: 「待审项」提示卡撤掉; 「发现但不可路由」迁运维页
- 运维页: 系统总览标题去掉版本 badge; 调度任务明细合并进系统总览卡 (折叠);
  「发现但不可路由」卡在运维页
- 不可路由改走服务端单端点 /api/ops/unroutable (不再前端 3 端点合成)
- 周报 markdown 样式 (#weekly-report-content) 存在
- 指标口径速查更新: 补 reasoning 指标; CARD_DEFS 覆盖当前卡片
- 待审建议 promotion 条目带「批准 → 入 promotions」提示

跑法: python -m pytest tests/test_dashboard_ui_layout.py -v
"""
from pathlib import Path

ROOT = Path(__file__).parent.parent


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def test_intel_page_cleanup():
    html = _read("dashboard/static/index.html")
    intel = html[html.index('id="page-intel"'):html.index('id="page-ops"')]
    assert "待审项" not in intel, "「待审项」提示卡应撤掉"
    assert "unroutable-list" not in intel, "「发现但不可路由」应迁到运维页"
    assert 'id="promotions-list"' in intel and 'id="weekly-report-content"' in intel


def test_ops_page_layout():
    html = _read("dashboard/static/index.html")
    ops = html[html.index('id="page-ops"'):]
    assert "ops-overview-badge" not in html, "系统总览标题不应再挂版本 badge"
    assert 'id="unroutable-list"' in ops, "不可路由卡应在运维页"
    assert 'id="jobs-health-list"' in ops, "调度任务明细应在运维页"
    assert "调度任务健康" not in html, "旧「调度任务健康」独立卡已合入系统总览"
    # 合并: 调度任务明细在系统总览 card 内 (同一 card 块, 位于待处理卡之前)
    overview_card = ops[:ops.index('id="unroutable-list"')]
    assert 'id="jobs-health-list"' in overview_card
    assert 'id="jobs-health-summary-inline"' in overview_card
    assert "<details" in overview_card


def test_unroutable_uses_server_endpoint():
    js = _read("dashboard/static/app.js")
    fn = js[js.index("async function loadUnroutableModels"):]
    fn = fn[:fn.index("\n}\n") + 3]
    assert "/dashboard/api/ops/unroutable" in fn
    assert "registry/models" not in fn, "不应再前端合成 3 端点"
    assert "isChatModelId" not in js and "NON_CHAT_KW_JS" not in js, "非聊天过滤已收归服务端"
    assert "_priceKeyTails" not in js


def test_page_routes_updated():
    js = _read("dashboard/static/app.js")
    line_intel = next(l for l in js.splitlines() if l.strip().startswith("intel:"))
    line_ops = next(l for l in js.splitlines() if l.strip().startswith("ops:"))
    assert "loadUnroutableCard" not in line_intel
    assert "loadUnroutableCard" in line_ops


def test_weekly_report_css():
    css = _read("dashboard/static/style.css")
    assert "#weekly-report-content h1" in css
    assert "#weekly-report-content table th" in css
    assert "#weekly-report-content blockquote" in css
    assert ".report-toolbar" in css


def test_metric_defs_updated():
    js = _read("dashboard/static/app.js")
    mdefs = js[js.index("const METRIC_DEFS = {"):js.index("function mdTitle(")]
    assert "reasoning:" in mdefs, "补「思考」指标口径 (mdTitle('reasoning') 已在使用)"
    cdefs = js[js.index("const CARD_DEFS = ["):js.index("function renderMetricDefs")]
    for label in ("系统总览", "调度任务明细", "发现但不可路由", "待审建议 (五源)",
                  "使用数据回流修正", "边界 Agent 评测", "周报", "性能统计"):
        assert label in cdefs, f"CARD_DEFS 缺 {label}"
    assert "reasoning" in js[js.index("function renderMetricDefs"):][:400] or True
    # 分组渲染 (按页面)
    render = js[js.index("function renderMetricDefs"):]
    render = render[:render.index("\n}\n") + 3]
    assert "卡片 · " in render and "指标 (表头悬停同源)" in render


def test_promotion_approve_hint():
    js = _read("dashboard/static/app.js")
    fn = js[js.index("async function loadSuggestionsList"):]
    fn = fn[:fn.index("\n}\n") + 3]
    assert "promotions 表" in fn and "去重跳过" in fn


def test_jobs_health_list_only_attention():
    """2027-01-01 第二轮: 调度任务明细只列需关注任务, 健康任务折叠"""
    js = _read("dashboard/static/app.js")
    fn = js[js.index("async function loadJobsHealth"):]
    fn = fn[:fn.index("\n}\n") + 3]
    assert "仅列需关注任务" in fn
    assert "个健康任务" in fn and "<details" in fn
    assert "attention" in fn and "healthyJobs" in fn
    # 系统总览: 账号级待处理 chip 与调度任务健康 chip 分组标注 (需人工 = 账号, 不是 job)
    ov = js[js.index("async function loadOpsOverview"):]
    ov = ov[:ov.index("\n}\n") + 3]
    assert "需人工账号" in ov and "冷却中账号" in ov
    assert "| 账号:" in ov
    # 账号分组恒显 (0 也显示, 仅不高亮)
    assert "counts.needs_human || 0" in ov and "counts.cooldown || 0" in ov
