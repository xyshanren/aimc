"""Agent 边界评测 (V6.23n POC) 测试

覆盖:
1. agent_eligible_models 成本闸门: 只放行 registry active + T0/T1 + 订阅/免费渠道
   (T1 按量-only 拒绝 / T2 拒绝 / inactive 拒绝)
2. 任务集自检: 参考解沙箱满分 + 反例被测试抓住 (确定性判定不虚)
3. agent_runner 采样执行: 参考解 3 次采样全过 → score 1.0; 错误实现 → 降分
   (persist 层走 mock, 不碰真库)

跑法: python -m pytest tests/test_agent_eval.py -q
"""

import asyncio
import sys
import types
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


def _install_mock_config():
    class _MockSettings:
        aimc_master_key = "0" * 64
        request_timeout = 30
        db_url = "sqlite+aiosqlite:///:memory:"
        db_path = "./data/aimc.db"

    sys.modules.setdefault("config", types.ModuleType("config"))
    sys.modules["config"].settings = _MockSettings()


_install_mock_config()


# ============================================================ 成本闸门

class _GateRouter:
    """registry cache + mock select_channel:
    - t0_sub:   T0 active, 有订阅渠道 → 应入选
    - t1_pay:   T1 active, 只有按量渠道 → 应拒绝 (成本闸门)
    - t2_free:  T2 active, 有免费渠道 → 应拒绝 (档位不够)
    - t0_dead:  T0 inactive → 应拒绝
    """

    def __init__(self):
        self._registry_cache = {
            "t0_sub": types.SimpleNamespace(model_id="t0_sub", status="active", tier="T0"),
            "t1_pay": types.SimpleNamespace(model_id="t1_pay", status="active", tier="T1"),
            "t2_free": types.SimpleNamespace(model_id="t2_free", status="active", tier="T2"),
            "t0_dead": types.SimpleNamespace(model_id="t0_dead", status="inactive", tier="T0"),
        }
        self.calls = []

    async def _auto_refresh_if_stale(self):
        return False

    def select_channel(self, model, messages=None, *a, **k):
        self.calls.append({"model": model, "billing_priority": k.get("billing_priority")})
        if model == "t0_sub":
            return {"name": "glm_bigmodel", "billing_mode": "subscription",
                    "_channel_model": "t0_sub-upstream"}
        if model == "t1_pay":
            # 只有按量渠道; select_channel 会"不饿死"回落 → 必须按 billing_mode 拦截
            return {"name": "siliconflow_aggregator", "billing_mode": "pay_per_token",
                    "_channel_model": "t1_pay-upstream"}
        return None


def test_agent_eligible_models_gate(monkeypatch):
    """只放行 T0/T1 + 订阅/免费渠道; 按量-only/T2/inactive 全部拒绝."""
    import gateway.router as router_mod
    from evaluation import agent_runner

    fake = _GateRouter()
    monkeypatch.setattr(router_mod, "route_engine", fake)

    items = asyncio.run(agent_runner.agent_eligible_models())
    assert [d["model"] for d in items] == ["t0_sub"], \
        f"应只放行 t0_sub, 实际 {[d['model'] for d in items]}"
    assert items[0]["channel_name"] == "glm_bigmodel"
    # 闸门必须用订阅/免费档位去选渠道 (成本闸门核心)
    assert all(c["billing_priority"] == ["subscription", "free"] for c in fake.calls)


# ============================================================ 任务集自检

def test_agent_tasks_self_check():
    """参考解沙箱满分 + 反例可抓 (确定性判定不虚) — 设计题惯例."""
    from evaluation.agent_tasks import self_check

    msgs = self_check()
    assert msgs, "自检应有输出"
    bad = [m for m in msgs if not m.startswith("✓")]
    assert not bad, "参考解未满分:\n" + "\n".join(bad)


def test_agent_task_antipatterns_caught():
    """三任务各注入典型错误实现, 必须被确定性 tests 抓住 (< 1.0)."""
    from evaluation.agent_tasks import AGENT_TASKS
    from evaluation.sandbox import evaluate_solution

    antis = {
        "a1_process_transactions": (
            "def process_transactions(text):\n"
            "    total = 0.0; pending = 0; refunds = []\n"
            "    for ln in text.splitlines():\n"
            "        if not ln: continue\n"
            "        parts = ln.split(',')\n"
            "        if len(parts) < 3: continue\n"
            "        amount = float(parts[1].replace(',', '').strip('\"'))\n"  # 只取第二段 → 千分位跨字段错
            "        tid = int(parts[0]); status = parts[-1]\n"
            "        if status == 'paid': total += amount\n"
            "        elif status == 'pending': pending += 1\n"
            "        elif status == 'refunded' and amount < 0: refunds.append(tid)\n"
            "    return {'total': round(total, 2), 'pending_count': pending,"
            " 'refunds': sorted(refunds)}\n"),
        "a2_log_pipeline": (
            "import json, math\n"
            "def analyze_jsonl(text):\n"
            "    by_service = {}; lats = []\n"
            "    for ln in text.splitlines():\n"
            "        try: obj = json.loads(ln)\n"
            "        except Exception: continue\n"
            "        if obj.get('level') == 'error':\n"
            "            by_service[obj.get('svc')] = by_service.get(obj.get('svc'), 0) + 1\n"
            "        else:\n"
            "            lats.append(obj.get('latency_ms', 0))  # 缺失当 0 → 错\n"
            "    xs = sorted(lats)\n"
            "    p95 = xs[min(len(xs) - 1, math.ceil(len(xs) * 0.95) - 1)] if lats else None\n"
            "    best = max(by_service.values()) if by_service else 0\n"
            "    busiest = min((k for k, v in by_service.items() if v == best))"
            " if by_service else ''\n"
            "    return {'by_service': dict(sorted(by_service.items())), 'p95_ms': p95,"
            " 'busiest': busiest}\n"),
        "a3_mini_shell": (
            "def run_shell(commands):\n"
            "    reg = 0; out = []\n"
            "    for c in commands:\n"
            "        p = c.split()\n"
            "        if p[0] == 'toggle': reg = 0 if reg % 2 == 0 else 1  # 反了\n"
            "        elif p[0] == 'push': out.append(str(reg))\n"
            "    return out\n"),
        # 视觉网格题: 颜色没看图 (猜错映射) → 必被 tests 抓住
        "a4_vision_grid": (
            "_G = [['red', None, 'green'], ['blue', 'yellow', 'green'],"
            " [None, 'red', 'blue']]\n"
            "def cell_color(r, c):\n"
            "    if 0 <= r < 3 and 0 <= c < 3:\n"
            "        return _G[r][c] or 'white'\n"
            "    return ''\n"
            "def count_color(color):\n"
            "    return sum(1 for row in _G for x in row if x == color)\n"),
    }
    for task in AGENT_TASKS:
        res = evaluate_solution("```python\n" + antis[task.id] + "```", task.tests)
        assert res["score"] < 1.0, f"{task.id} 应抓错误实现, 却满分 {res}"


# ============================================================ 采样执行 (mock 上游 + 不碰真库)

class _MockPersist:
    inserted: list = []


def test_run_agent_eval_sampling(monkeypatch):
    """参考解 3 采样全过 → score 1.0; 渠道选择必须用订阅/免费档位."""
    from evaluation import upstream as up_mod
    from evaluation import agent_runner

    refs = {
        "a1_process_transactions": (
            "def _money(s):\n    return float(s.replace(',', '').strip('\"'))\n"
            "def process_transactions(text):\n"
            "    total = 0.0; pending = 0; refunds = []\n"
            "    lines = [ln.strip() for ln in text.splitlines()]\n"
            "    lines = lines[1:] if lines and not lines[0][0].isdigit() else lines\n"
            "    for ln in lines:\n"
            "        if not ln: continue\n"
            "        parts = ln.split(',')\n"
            "        if len(parts) < 3 or not parts[0].isdigit(): continue\n"
            "        tid = int(parts[0]); status = parts[-1]\n"
            "        amount = _money(','.join(parts[1:-1]))\n"
            "        if status == 'paid': total += amount\n"
            "        elif status == 'pending': pending += 1\n"
            "        elif status == 'refunded' and amount < 0: refunds.append(tid)\n"
            "    return {'total': round(total, 2), 'pending_count': pending,"
            " 'refunds': sorted(refunds)}\n"),
        "a2_log_pipeline": (
            "import json, math\n"
            "def analyze_jsonl(text):\n"
            "    by_service = {}; lats = []; err_counts = {}\n"
            "    for ln in text.splitlines():\n"
            "        ln = ln.strip()\n"
            "        if not ln: continue\n"
            "        try: obj = json.loads(ln)\n"
            "        except json.JSONDecodeError: continue\n"
            "        svc = obj.get('svc') or '?'\n"
            "        if obj.get('level') == 'error':\n"
            "            err_counts[svc] = err_counts.get(svc, 0) + 1\n"
            "        else:\n"
            "            lat = obj.get('latency_ms')\n"
            "            if isinstance(lat, (int, float)): lats.append(lat)\n"
            "    p95 = None\n"
            "    if lats:\n"
            "        xs = sorted(lats)\n"
            "        idx = min(len(xs) - 1, math.ceil(len(xs) * 0.95) - 1)\n"
            "        p95 = xs[idx]\n"
            "    busiest = ''\n"
            "    if err_counts:\n"
            "        best = max(err_counts.values())\n"
            "        busiest = min((k for k, v in err_counts.items() if v == best))\n"
            "    return {'by_service': dict(sorted(err_counts.items())), 'p95_ms': p95,"
            " 'busiest': busiest}\n"),
        "a3_mini_shell": (
            "def run_shell(commands):\n"
            "    reg = 0; out = []\n"
            "    for c in commands:\n"
            "        parts = c.split()\n"
            "        if not parts: continue\n"
            "        op = parts[0]\n"
            "        if op == 'set' and len(parts) > 1: reg = int(parts[1])\n"
            "        elif op == 'add' and len(parts) > 1: reg += int(parts[1])\n"
            "        elif op == 'toggle': reg = 1 if reg % 2 == 0 else 0\n"
            "        elif op == 'push': out.append(str(reg))\n"
            "        elif op == 'cmp' and len(parts) > 1:\n"
            "            n = int(parts[1])\n"
            "            out.append('gt' if reg > n else ('lt' if reg < n else 'eq'))\n"
            "    return out\n"),
        "a4_vision_grid": (
            "_G = [['blue', None, 'red'], ['green', 'yellow', 'green'],"
            " [None, 'red', 'blue']]\n"
            "def cell_color(r, c):\n"
            "    if 0 <= r < 3 and 0 <= c < 3:\n"
            "        return _G[r][c] or 'white'\n"
            "    return ''\n"
            "def count_color(color):\n"
            "    if color not in ('red', 'green', 'blue', 'yellow'):\n"
            "        return 0\n"
            "    return sum(1 for row in _G for x in row if x == color)\n"),
    }

    calls = {"n": 0, "priorities": [], "saw_image": []}

    async def _fake_upstream(base_url, api_key, upstream, messages, max_tokens, timeout):
        calls["n"] += 1
        content = messages[0]["content"]
        if isinstance(content, list):
            # 多模态任务: content parts (text + image_url)
            prompt = " ".join(p.get("text", "") for p in content if p.get("type") == "text")
            calls["saw_image"].append(any(p.get("type") == "image_url" for p in content))
        else:
            prompt = content
        # 按 prompt 特征匹配参考解
        if "process_transactions" in prompt:
            code = refs["a1_process_transactions"]
        elif "analyze_jsonl" in prompt:
            code = refs["a2_log_pipeline"]
        elif "cell_color" in prompt:
            code = refs["a4_vision_grid"]
        else:
            code = refs["a3_mini_shell"]
        return {"content": "```python\n" + code + "```",
                "prompt_tokens": 10, "completion_tokens": 5}, None

    monkeypatch.setattr(up_mod, "_call_upstream", _fake_upstream)
    monkeypatch.setattr(up_mod, "_validate_target", lambda url: True)

    insert_hits = []
    orig_insert = agent_runner._insert

    async def _fake_insert(run):
        insert_hits.append(run)
        return 1

    monkeypatch.setattr(agent_runner, "_insert", _fake_insert)

    class _Router:
        async def _auto_refresh_if_stale(self):
            return False

        def select_channel(self, model, messages=None, *a, **k):
            calls["priorities"].append(k.get("billing_priority"))
            return {"name": "glm_bigmodel", "billing_mode": "subscription",
                    "base_url": "https://x/v1", "api_key": "k", "_channel_model": "up"}

    import gateway.router as router_mod
    monkeypatch.setattr(router_mod, "route_engine", _Router())

    n = asyncio.run(agent_runner.run_agent_eval("t0_sub", samples=3))
    assert n == 4, "4 个任务各 1 行 (含 a4 视觉网格)"
    assert all(r.passed == 3 and r.score == 1.0 for r in insert_hits), \
        f"参考解应 3/3 全过: {[(r.task_id, r.passed) for r in insert_hits]}"
    assert calls["saw_image"] == [True] * 3, "a4 视觉任务应带 image_url part 发给上游 (3 采样)"
    assert all(p == ["subscription", "free"] for p in calls["priorities"]), \
        "agent 评测渠道必须收敛到订阅/免费档"


def test_run_agent_eval_skips_vision_for_text_model(monkeypatch):
    """2026-12-18: 文本模型跳过多模态任务 (status=skipped, 不调上游, 不算 0 分)."""
    from datetime import datetime
    from evaluation import upstream as up_mod
    from evaluation import agent_runner

    calls = {"n": 0}

    async def _fake_upstream(base_url, api_key, upstream, messages, max_tokens, timeout):
        calls["n"] += 1
        c = messages[0]["content"]
        assert isinstance(c, str), "文本模型不应收到 image content parts"
        return {"content": "```python\nprint(1)\n```"}, None

    monkeypatch.setattr(up_mod, "_call_upstream", _fake_upstream)
    monkeypatch.setattr(up_mod, "_validate_target", lambda url: True)

    hits = []

    async def _fake_insert(run):
        hits.append(run)
        return 1

    monkeypatch.setattr(agent_runner, "_insert", _fake_insert)

    class _Router:
        def __init__(self):
            self._registry_cache = {"t0_text": types.SimpleNamespace(modality="text")}

        async def _auto_refresh_if_stale(self):
            return False

        def select_channel(self, model, messages=None, *a, **k):
            return {"name": "glm_bigmodel", "billing_mode": "subscription",
                    "base_url": "https://x/v1", "api_key": "k", "_channel_model": "up"}

    import gateway.router as router_mod
    monkeypatch.setattr(router_mod, "route_engine", _Router())

    n = asyncio.run(agent_runner.run_agent_eval("t0_text", samples=1))
    assert n == 4, "四类任务各落一行 (视觉任务落 skipped)"
    by = {r.task_id: r for r in hits}
    a4 = by["a4_vision_grid"]
    assert a4.status == "skipped" and a4.score is None and a4.samples == 0
    assert "text" in a4.detail
    assert all(by[t].status == "completed" for t in
               ("a1_process_transactions", "a2_log_pipeline", "a3_mini_shell"))
    assert calls["n"] == 3, "视觉任务不应调用上游; 3 个文本任务 × 1 采样 = 3 次"

    # 聚合: skipped 归 tasks_skipped, 不计失败/0 分; 逐任务明细带简述
    rows = [types.SimpleNamespace(
        model=r.model, task_id=r.task_id, status=r.status, samples=r.samples,
        passed=r.passed, score=r.score, detail=r.detail or "", suite_version=r.suite_version,
        created_at=datetime.now()) for r in hits]
    agg = agent_runner.aggregate_latest_runs(rows)[0]
    assert agg["tasks"] == 4 and agg["tasks_skipped"] == 1 and agg["tasks_failed"] == 0
    assert agg["samples"] == 3
    a4d = [d for d in agg["task_details"] if d["task_id"] == "a4_vision_grid"][0]
    assert a4d["status"] == "skipped" and a4d["desc"], "逐任务明细应带任务简述"


def test_call_model_retry_backoff_and_budget(monkeypatch):
    """2026-12-18: 429 重试按可配退避 (8/16/30s); 推理模型 token 预算已放大."""
    import config as config_mod
    from evaluation import upstream as up_mod
    from evaluation import agent_runner
    from evaluation.agent_tasks import AGENT_TASKS

    settings = config_mod.settings
    monkeypatch.setattr(settings, "eval_retry_429", 3, raising=False)
    monkeypatch.setattr(settings, "eval_retry_backoff_seconds", [8.0, 16.0, 30.0], raising=False)

    waits = []

    async def _fake_sleep(x):
        waits.append(x)

    monkeypatch.setattr(agent_runner.asyncio, "sleep", _fake_sleep)

    seq = {"n": 0, "max_tokens": []}

    async def _fake_upstream(base_url, api_key, upstream, messages, max_tokens, timeout):
        seq["n"] += 1
        seq["max_tokens"].append(max_tokens)
        if seq["n"] <= 2:
            return None, 'HTTP 429: {"error":{"message":"resource pool tpm exhausted"}}'
        return {"content": "```python\nprint(1)\n```"}, None

    monkeypatch.setattr(up_mod, "_call_upstream", _fake_upstream)

    task = AGENT_TASKS[0]
    content, err = asyncio.run(agent_runner._call_model("https://x/v1", "k", "up", task))
    assert err is None and "print(1)" in content
    assert seq["n"] == 3, "两次 429 后第三次应成功"
    assert waits == [8.0, 16.0], f"退避应按配置: {waits}"
    assert task.max_tokens >= 8192 and all(m == task.max_tokens for m in seq["max_tokens"]), \
        "推理模型预算应透传给上游 (>= 8192)"


def test_aggregate_latest_runs_latest_batch():
    """2026-12-18: 最近一轮口径 — 每任务取最新一行, 供给失败单列不计 0 分, 带逐任务明细."""
    from datetime import datetime, timedelta
    from evaluation.agent_runner import aggregate_latest_runs

    t0 = datetime(2026, 12, 6, 10, 0, 0)

    def row(model, task, status, passed=0, samples=3, score=0.0, detail="", at=None,
            suite="2026-12-06.1"):
        return types.SimpleNamespace(
            model=model, task_id=task, status=status, samples=samples, passed=passed,
            score=score, detail=detail, suite_version=suite, created_at=at or t0)

    # 行按 id 倒序 (与查询一致); 同一任务多轮时只认最新一行
    rows = [
        row("m69", "a3_mini_shell", "completed", 2, 3, 0.6667, at=t0 + timedelta(days=1), suite="2026-12-18.1"),
        row("m69", "a2_log_pipeline", "completed", 2, 3, 0.6667, at=t0 + timedelta(days=1), suite="2026-12-18.1"),
        row("m69", "a1_process_transactions", "completed", 1, 3, 0.3333, at=t0 + timedelta(days=1), suite="2026-12-18.1"),
        row("m69", "a3_mini_shell", "supply_failed"),
        row("m69", "a2_log_pipeline", "supply_failed"),
        row("m69", "a1_process_transactions", "supply_failed"),
        row("glm", "a3_mini_shell", "completed", 3, 3, 1.0, at=t0 + timedelta(days=2)),
        row("glm", "a2_log_pipeline", "completed", 0, 3, 0.0, at=t0 + timedelta(days=2)),
        row("glm", "a1_process_transactions", "completed", 0, 3, 0.0, at=t0 + timedelta(days=2)),
        row("glm", "a3_mini_shell", "completed", 3, 3, 1.0),
        row("glm", "a2_log_pipeline", "completed", 0, 3, 0.0),
        row("glm", "a1_process_transactions", "completed", 0, 3, 0.0),
        row("kimi", "a3_mini_shell", "supply_failed"),
        row("kimi", "a2_log_pipeline", "supply_failed"),
        row("kimi", "a1_process_transactions", "supply_failed"),
        # 文本模型: 视觉任务落 skipped (不计失败/0 分), 聚合 tasks=4
        row("txt", "a4_vision_grid", "skipped", 0, 0, None, at=t0 - timedelta(days=1), suite="2026-12-18.2"),
        row("txt", "a3_mini_shell", "completed", 3, 3, 1.0, at=t0 - timedelta(days=1), suite="2026-12-18.2"),
        row("txt", "a2_log_pipeline", "completed", 2, 3, 0.6667, at=t0 - timedelta(days=1), suite="2026-12-18.2"),
        row("txt", "a1_process_transactions", "completed", 1, 3, 0.3333, at=t0 - timedelta(days=1), suite="2026-12-18.2"),
    ]
    aggs = aggregate_latest_runs(rows)
    assert [a["model"] for a in aggs] == ["glm", "m69", "kimi", "txt"], "按 last_at 倒序"
    by = {a["model"]: a for a in aggs}

    a = by["m69"]
    assert a["tasks"] == 3 and a["tasks_ok"] == 3 and a["tasks_failed"] == 0
    assert (a["passed"], a["samples"]) == (5, 9)
    assert a["score"] == round(5 / 9, 4)
    assert a["suite"] == "2026-12-18.1"
    assert {d["task_id"] for d in a["task_details"]} == {
        "a1_process_transactions", "a2_log_pipeline", "a3_mini_shell"}
    assert all(d["title"] for d in a["task_details"]), "逐任务明细应带任务标题"
    assert all(d["desc"] for d in a["task_details"]), "逐任务明细应带任务简述"

    g = by["glm"]
    assert g["tasks"] == 3 and (g["passed"], g["samples"]) == (3, 9), "多轮只取最新一轮"

    k = by["kimi"]
    assert k["tasks_failed"] == 3 and k["tasks_ok"] == 0 and k["score"] is None, \
        "全供给失败的模型仍在列表里, 不计 0 分"

    t = by["txt"]
    assert t["tasks"] == 4 and t["tasks_skipped"] == 1 and t["tasks_failed"] == 0
    assert (t["passed"], t["samples"]) == (6, 9), "skipped 不计入通过率分母"


def test_agent_eval_expand_state_survives_auto_refresh():
    """2026-12-18: 评测页 20s 定时刷新会重建表格 — 展开态须由 _agentEvalExpanded 保持."""
    src = (PROJECT_ROOT / "dashboard" / "static" / "app.js").read_text(encoding="utf-8")
    assert "const _agentEvalExpanded = new Set();" in src
    assert "function toggleAgentEvalDetail(row)" in src
    assert 'onclick="toggleAgentEvalDetail(this)"' in src
    assert "const opened = _agentEvalExpanded.has(r.model);" in src
    assert "style=\"display:' + (opened ? '' : 'none')" in src


def test_eval_page_on_demand_refresh():
    """2026-12-18: 评测页取消 20s 常驻轮询 — 进页拉一次, 仅运行中 5s 跟进度."""
    src = (PROJECT_ROOT / "dashboard" / "static" / "app.js").read_text(encoding="utf-8")
    assert "eval:     { title: '评测', ms: 0" in src
    assert "/dashboard/api/eval/running" in src
    assert "function scheduleEvalPoll()" in src and "function stopEvalPoll()" in src
    assert "_pageTimer = page.ms ? setInterval(runAll, page.ms) : null;" in src
    routes = (PROJECT_ROOT / "dashboard" / "api" / "eval.py").read_text(encoding="utf-8")  # C1 拆分后
    assert '@router.get("/api/eval/running")' in routes
    assert '_USAGE_FEEDBACK_RUNNING = True' in routes and '_USAGE_FEEDBACK_RUNNING = False' in routes


def test_agent_suggest_rules():
    """V6.25: agent 评测 → 分级/入组建议 (降档 <45% / 入组 ≥70% 且缺组)."""
    from evaluation.agent_runner import agent_eval_suggestion_hits

    def agg(passed, tasks=3, samples=9):
        return {"model": "m", "tasks": tasks, "passed": passed, "samples": samples}

    # 低分 T1 不在 strong → 降档建议 (T1→T2)
    hits = agent_eval_suggestion_hits(agg(3), "T1", {"tier:balanced"})
    dem = [h for h in hits if h["change_type"] == "tier_change"]
    assert dem and dem[0]["suggested_value"] == "T2", f"低分应建议降档, 实际 {hits}"

    # 高分 T0 不在 flagship → 入组建议; 已是成员 → 不再建议 (也不降档)
    hits2 = agent_eval_suggestion_hits(agg(7), "T0", set())
    assert any(h["change_type"] == "add_to_group" and h["suggested_value"] == "tier:flagship"
               for h in hits2)
    hits3 = agent_eval_suggestion_hits(agg(7), "T0", {"tier:flagship"})
    assert not any(h["change_type"] == "add_to_group" for h in hits3), "已是成员不应建议入组"

    # 任务数不足 (只完成 1 个) → 不判
    assert agent_eval_suggestion_hits(agg(3, tasks=1, samples=3), "T1", set()) == []

    # 高分不强推升档 (0.89 T1 → 无 tier_change 建议)
    hits4 = agent_eval_suggestion_hits(agg(8), "T1", {"tier:strong"})
    assert not any(h["change_type"] == "tier_change" for h in hits4), \
        "agent 单源不做升档 (flash 0.89 升 T0 荒谬)"

    # based_on 带 source=agent_eval (建议中心可按来源过滤/追溯)
    assert hits2[0]["based_on"]["source"] == "agent_eval"


# ============================================================ usage_logs 补写 (V6.x 2026-12-31)

def test_call_model_logs_usage(monkeypatch):
    """传 channel 时每次上游调用写一行 usage_logs (group_id=eval:agent)."""
    from evaluation import upstream as up_mod
    from evaluation import agent_runner
    from evaluation.agent_tasks import AGENT_TASKS
    import gateway.proxy as proxy_mod

    logged = []

    async def _fake_write(**kw):
        logged.append(kw)

    async def _fake_upstream(base_url, api_key, upstream, messages, max_tokens, timeout):
        return {"content": "ok", "prompt_tokens": 123, "completion_tokens": 45}, None

    monkeypatch.setattr(up_mod, "_call_upstream", _fake_upstream)
    monkeypatch.setattr(proxy_mod, "_write_usage_log", _fake_write)
    monkeypatch.setattr(proxy_mod, "_estimate_cost", lambda *a, **k: 0.0)
    monkeypatch.setattr(proxy_mod, "_estimate_list_cost", lambda *a, **k: 1.23)

    channel = {"id": 5, "account_id": 7, "name": "sensenova_official"}
    content, err = asyncio.run(
        agent_runner._call_model("https://x/v1", "k", "up", AGENT_TASKS[0],
                                 channel=channel, model="m-test"))
    assert err is None and content == "ok"
    assert len(logged) == 1
    row = logged[0]
    assert row["group_id"] == "eval:agent"
    assert row["channel_id"] == 5 and row["account_id"] == 7
    assert row["model"] == "m-test"
    assert row["input_tokens"] == 123 and row["output_tokens"] == 45
    assert row["status_code"] == 200
    assert row["error_type"] is None and row["needs_human"] is None
    assert row["cost_estimate"] == 0.0 and row["list_cost_estimate"] == 1.23


def test_log_eval_usage_error_row(monkeypatch):
    """失败也落一行: status_code 从 'HTTP 429:' 解析 + classify 分类."""
    import gateway.proxy as proxy_mod
    from evaluation import agent_runner

    logged = []

    async def _fake_write(**kw):
        logged.append(kw)

    monkeypatch.setattr(proxy_mod, "_write_usage_log", _fake_write)
    monkeypatch.setattr(proxy_mod, "_estimate_cost", lambda *a, **k: None)
    monkeypatch.setattr(proxy_mod, "_estimate_list_cost", lambda *a, **k: None)

    channel = {"id": 5, "account_id": 7}
    asyncio.run(agent_runner._log_eval_usage(
        channel, "m-test", None,
        'HTTP 429: {"error":{"message":"resource pool tpm exhausted"}}', 120))
    assert len(logged) == 1
    row = logged[0]
    assert row["status_code"] == 429
    assert row["error_type"] == "rate_limited"
    assert row["input_tokens"] == 0 and row["output_tokens"] == 0
    assert row["group_id"] == "eval:agent"


def test_log_eval_usage_never_raises(monkeypatch):
    """写日志失败不得打断评测 (只 warning)."""
    import gateway.proxy as proxy_mod
    from evaluation import agent_runner

    async def _boom(**kw):
        raise RuntimeError("db is down")

    monkeypatch.setattr(proxy_mod, "_write_usage_log", _boom)
    monkeypatch.setattr(proxy_mod, "_estimate_cost", lambda *a, **k: None)
    monkeypatch.setattr(proxy_mod, "_estimate_list_cost", lambda *a, **k: None)

    # 不抛异常即通过
    asyncio.run(agent_runner._log_eval_usage(
        {"id": 5, "account_id": 7}, "m", {"content": "x"}, None, 10))


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))