"""评测 P3 使用数据回流修正 — 测试 (2026-12-04)

覆盖:
1. 画像聚合 (usage_logs → UsageStats: 成功率/组分布/延迟)
2. 四条规则 (降档 / 升档需评测双证据 / fallback 入组 / 30d 零用量移出)
3. 边界: 样本不足不判、成员太新不判、T3 不再降、单模型建议数上限
4. 落库去重 (同 model+type+value 的 pending 不重复写)
5. dashboard API: 列表按 source=usage_feedback 过滤 + 触发端点

跑法: python -m pytest tests/test_usage_feedback.py -q
"""

import asyncio
import sys
import types
from datetime import datetime, timedelta
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


def _install_mock_env():
    class _MockSettings:
        aimc_master_key = "test-key"
        db_url = "sqlite+aiosqlite:///:memory:"
        db_path = "./data/aimc.db"
        route_refresh_interval = 600
        port = 18080

    sys.modules.setdefault("config", types.ModuleType("config"))
    sys.modules["config"].settings = _MockSettings()


_install_mock_env()


@pytest.fixture()
async def db_session():
    import warnings

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import StaticPool

    from db.models import Base

    engine = create_async_engine(
        "sqlite+aiosqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        yield session
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        await engine.dispose()


# ============================================================ 画像

async def _seed_usage(session, model, n_ok, n_fail, group_id=None,
                      error_type="rate_limited", days_ago=1):
    from db.models import UsageLog
    ts = datetime.now() - timedelta(days=days_ago)
    for _ in range(n_ok):
        session.add(UsageLog(model=model, group_id=group_id, status_code=200,
                             latency_ms=1200, input_tokens=500, output_tokens=200,
                             created_at=ts))
    for _ in range(n_fail):
        session.add(UsageLog(model=model, group_id=group_id, status_code=429,
                             error_type=error_type, latency_ms=300, created_at=ts))
    await session.commit()


def test_collect_usage_aggregates(db_session):
    from evaluation.usage_feedback import collect_usage

    async def _run():
        await _seed_usage(db_session, "m-flaky", n_ok=15, n_fail=5, group_id="tier:strong")
        await _seed_usage(db_session, "m-old", n_ok=3, n_fail=0, days_ago=60)  # 窗口外
        return await collect_usage(db_session, window_days=14)

    stats = asyncio.run(_run())
    assert set(stats) == {"m-flaky"}, "窗口外的老数据不应进画像"
    s = stats["m-flaky"]
    assert s.total == 20 and s.ok == 15
    assert abs(s.success_rate - 0.75) < 1e-6
    assert s.group_count["tier:strong"] == 20
    assert s.group_ok["tier:strong"] == 15
    assert s.error_types["rate_limited"] == 5
    assert s.avg_latency_ms() is not None


def test_collect_usage_excludes_eval_traffic(db_session):
    """V6.x (2026-12-31): group_id=eval:agent 的 agent 评测流量不进用量画像."""
    from evaluation.usage_feedback import collect_usage

    async def _run():
        await _seed_usage(db_session, "m-prod", n_ok=5, n_fail=0)
        await _seed_usage(db_session, "m-prod", n_ok=3, n_fail=2, group_id="eval:agent")
        return await collect_usage(db_session, window_days=14)

    stats = asyncio.run(_run())
    assert stats["m-prod"].total == 5, "评测流量不应计入生产用量"
    assert "eval:agent" not in stats["m-prod"].group_count


# ============================================================ transcript 行为信号 (V6.23k)

async def _seed_transcripts(db_session, model_col, skeleton, status, ts=None):
    from db.models import RequestTranscript
    db_session.add(RequestTranscript(
        model=model_col, message_skeleton=skeleton, status_code=status,
        request_body="x", response_body="", created_at=ts or datetime.now()))
    await db_session.commit()


def test_collect_transcript_signals_from_skeleton(db_session):
    """V6.23k: 深度/工具信号从 skeleton 汇总 token 取, 按 m~ 解析后模型聚合."""
    from evaluation.usage_feedback import collect_transcript_signals

    async def _run():
        # 组路由: model 列是 tier:xxx, 必须按 m~ 归到 deepseek-flash
        await _seed_transcripts(db_session, "tier:strong",
                                "s~u=221,tc=3,tr=3|m~deepseek-flash|tools=2|user~str", 200)
        await _seed_transcripts(db_session, "tier:strong",
                                "s~u=228,tc=2,tr=2|m~deepseek-flash|a~tc[t1]~str", 429)
        # 旧行无汇总: model 列是精确路由名 (V6.23k 前), a~tc token 兜底记工具回合
        await _seed_transcripts(db_session, "deepseek-flash", "a~tc[t1]~str", 200)
        # 无 m~ + tier 组名 → 丢弃 (无法归模型)
        await _seed_transcripts(db_session, "tier:weak", "s~u=3,tc=0,tr=0|user~str", 200)
        return await collect_transcript_signals(db_session, window_days=14)

    sig = asyncio.run(_run())
    assert set(sig) == {"deepseek-flash"}, f"应按 m~ 归并, 实际 {set(sig)}"
    s = sig["deepseek-flash"]
    assert s.samples == 3
    assert s.depth_median == 224, f"深度中位应为 median([221,228])=224, 实际 {s.depth_median}"
    assert s.tool_rounds == 3, "3 个工具回合 (2 汇总 + 1 旧行兜底)"
    assert s.tool_fail == 1
    assert abs(s.tool_fail_rate - 1 / 3) < 1e-6


# ============================================================ 规则

def _ctx(member_of=None, registry_tier=None, eval_tier=None, member_since=None):
    from evaluation.usage_feedback import MembershipCtx
    return MembershipCtx(
        member_of=member_of or {},
        member_since=member_since or {},
        registry_tier=registry_tier or {},
        eval_tier=eval_tier or {},
    )


def _stats(model, total, ok, groups=None, group_ok=None, errors=None):
    from collections import Counter
    from evaluation.usage_feedback import UsageStats
    s = UsageStats(model=model, total=total, ok=ok)
    if errors:
        s.error_types = Counter(errors)
    if groups:
        s.group_count = Counter(groups)
    if group_ok:
        s.group_ok = Counter(group_ok)
    return s


def test_rule_demote_on_low_success():
    """降档只看"非供给侧"失败 — 质量/可用性证据 (upstream_5xx/model_unsupported 等)."""
    from evaluation.usage_feedback import apply_rules
    stats = {"m-flaky": _stats("m-flaky", 40, 30,
                               errors={"upstream_5xx": 6, "model_unsupported": 4})}
    ctx = _ctx(member_of={"m-flaky": {"tier:flagship"}}, registry_tier={"m-flaky": "T0"})
    hits = apply_rules(stats, ctx)
    demote = [h for h in hits if h.change_type == "tier_change"]
    assert len(demote) == 1
    assert demote[0].suggested_value == "T1" and demote[0].current_value == "T0"
    assert "成功率" in demote[0].reason
    assert demote[0].based_on["source"] == "usage_feedback"
    assert demote[0].based_on["quality_failures"] == 10


def test_rule_skips_demote_when_supply_dominated():
    """供给侧失败 (429/配额) 主导时不降档 — 2026-12-04 生产 dry-run 实证教训:
    glm-5.3 79% / kimi-k3 3% 成功率全是 rate_limited/quota_exhausted, 属供给问题."""
    from evaluation.usage_feedback import apply_rules
    stats = {"m-supply": _stats("m-supply", 134, 106,
                                errors={"rate_limited": 24, "quota_exhausted": 4})}
    ctx = _ctx(member_of={"m-supply": {"tier:flagship"}}, registry_tier={"m-supply": "T0"})
    notes: list[str] = []
    hits = apply_rules(stats, ctx, notes_out=notes)
    assert not [h for h in hits if h.change_type == "tier_change"]
    assert notes and "供给侧" in notes[0]


def test_rule_demote_needs_quality_volume():
    """非供给失败太少 (< MIN_QUALITY_FAILURES) 不判 — 小样本不扣帽子."""
    from evaluation.usage_feedback import apply_rules
    stats = {"m-few": _stats("m-few", 40, 37, errors={"upstream_5xx": 3})}
    ctx = _ctx(member_of={"m-few": {"tier:strong"}}, registry_tier={"m-few": "T1"})
    assert not [h for h in apply_rules(stats, ctx) if h.change_type == "tier_change"]


def test_rule_demote_needs_min_samples():
    from evaluation.usage_feedback import apply_rules
    stats = {"m-new": _stats("m-new", 5, 1)}  # 样本不足 20
    ctx = _ctx(member_of={"m-new": {"tier:strong"}}, registry_tier={"m-new": "T1"})
    assert not [h for h in apply_rules(stats, ctx) if h.change_type == "tier_change"]


def test_rule_demote_stops_at_t3():
    from evaluation.usage_feedback import apply_rules
    stats = {"m-low": _stats("m-low", 50, 20)}
    ctx = _ctx(member_of={"m-low": {"tier:light"}}, registry_tier={"m-low": "T3"})
    assert not [h for h in apply_rules(stats, ctx) if h.change_type == "tier_change"]


def test_rule_promote_requires_eval_evidence():
    from evaluation.usage_feedback import apply_rules
    stats = {"m-good": _stats("m-good", 80, 80)}
    # 无评测定级 → 不升档
    ctx = _ctx(member_of={"m-good": {"tier:strong"}}, registry_tier={"m-good": "T1"})
    assert not [h for h in apply_rules(stats, ctx) if h.change_type == "tier_change"]
    # 评测定级更高 + 用量强 → 升档
    ctx2 = _ctx(member_of={"m-good": {"tier:strong"}}, registry_tier={"m-good": "T1"},
                eval_tier={"m-good": "T0"})
    promote = [h for h in apply_rules(stats, ctx2) if h.change_type == "tier_change"]
    assert len(promote) == 1 and promote[0].suggested_value == "T0"
    # 评测定级不高于当前 → 不升档
    ctx3 = _ctx(member_of={"m-good": {"tier:strong"}}, registry_tier={"m-good": "T1"},
                eval_tier={"m-good": "T2"})
    assert not [h for h in apply_rules(stats, ctx3) if h.change_type == "tier_change"]


def test_rule_add_to_group_for_fallback_traffic():
    from evaluation.usage_feedback import apply_rules
    stats = {"m-fallback": _stats("m-fallback", 30, 28,
                                  groups={"tier:vision": 30}, group_ok={"tier:vision": 28})}
    ctx = _ctx(member_of={"m-fallback": {"tier:light"}}, registry_tier={"m-fallback": "T2"})
    hits = [h for h in apply_rules(stats, ctx) if h.change_type == "add_to_group"]
    assert len(hits) == 1 and hits[0].suggested_value == "tier:vision"
    # 已是成员 → 不建议
    ctx2 = _ctx(member_of={"m-fallback": {"tier:vision"}}, registry_tier={"m-fallback": "T2"})
    assert not [h for h in apply_rules(stats, ctx2) if h.change_type == "add_to_group"]


def test_rule_fallback_low_success_leaves_note_not_suggestion():
    """fallback 有量但成功率低 → 不建议入组 (必被拒), 只留痕.
    生产实证: kimi-k3 已软删出 flagship, 仍有 149 次 fallback 落进去, 成功率 3%."""
    from evaluation.usage_feedback import apply_rules
    stats = {"m-dead-fallback": _stats("m-dead-fallback", 149, 5,
                                       groups={"tier:flagship": 149},
                                       group_ok={"tier:flagship": 5},
                                       errors={"rate_limited": 144})}
    ctx = _ctx(member_of={}, registry_tier={"m-dead-fallback": "T0"})
    notes: list[str] = []
    hits = apply_rules(stats, ctx, notes_out=notes)
    assert not [h for h in hits if h.change_type == "add_to_group"]
    assert any("fallback" in n for n in notes)


def test_rule_remove_dead_member_and_fresh_guard():
    from evaluation.usage_feedback import apply_rules
    ctx = _ctx(
        member_of={"m-dead": {"tier:strong"}, "m-fresh": {"tier:strong"}},
        member_since={
            ("m-dead", "tier:strong"): datetime.now() - timedelta(days=60),
            ("m-fresh", "tier:strong"): datetime.now() - timedelta(days=2),  # 入组未满 7 天
        },
        registry_tier={"m-dead": "T1", "m-fresh": "T1"},
    )
    hits = apply_rules({}, ctx, alive_models=set())
    remove = [h for h in hits if h.change_type == "remove_from_group"]
    models = {h.model for h in remove}
    assert "m-dead" in models
    assert "m-fresh" not in models, "刚入组的新模型不应被判死成员"
    # suggested_value 必须带组名 (apply_suggestions 据此找组; 留空 = 应用时 SKIP
    # 却被标 applied → 批准/应用完下周又出现同一条建议, 2026-12-09 修)
    dead = [h for h in remove if h.model == "m-dead"]
    assert dead[0].suggested_value == "tier:strong"
    assert dead[0].current_value == "tier:strong"
    # 30d 内有用量 → 不移出
    hits2 = apply_rules({}, ctx, alive_models={"m-dead"})
    assert "m-dead" not in {h.model for h in hits2 if h.change_type == "remove_from_group"}


def test_rule_caps_suggestions_per_model():
    from evaluation.usage_feedback import MAX_SUGGESTIONS_PER_MODEL, apply_rules
    stats = {"m-noisy": _stats("m-noisy", 60, 40,
                               groups={"tier:a": 40, "tier:b": 40},
                               group_ok={"tier:a": 40, "tier:b": 40},
                               errors={"rate_limited": 20})}
    ctx = _ctx(member_of={"m-noisy": {"tier:c"}}, registry_tier={"m-noisy": "T0"})
    hits = [h for h in apply_rules(stats, ctx) if h.model == "m-noisy"]
    assert 0 < len(hits) <= MAX_SUGGESTIONS_PER_MODEL


# ============================================================ 落库去重

def test_write_suggestions_dedupes(db_session):
    from evaluation.usage_feedback import RuleHit, write_suggestions

    hit = RuleHit(model="m-x", change_type="tier_change", suggested_value="T1",
                  current_value="T0", reason="r", confidence=0.6,
                  based_on={"source": "usage_feedback"})

    async def _run():
        n1 = await write_suggestions(db_session, [hit])
        n2 = await write_suggestions(db_session, [hit])  # 同一条 pending 已在 → 跳过
        return n1, n2

    n1, n2 = asyncio.run(_run())
    assert n1 == 1 and n2 == 0


# ============================================================ dashboard API

def test_usage_suggestions_api_filters_by_source(db_session, monkeypatch):
    import dashboard.api.eval as dr  # C1 拆分后: 评测端点在 api/eval.py
    import evaluation.usage_feedback as uf
    from db.models import ModelChangeSuggestion

    monkeypatch.setattr(dr, "async_session_factory", lambda: db_session)

    async def _run():
        # 一条 P3 的 + 一条方案A 的 (无 source 标记)
        db_session.add(ModelChangeSuggestion(
            model_id="m-p3", change_type="tier_change", suggested_value="T1",
            current_value="T0", reason="p3 reason", confidence=0.6,
            based_on='{"source": "usage_feedback", "total": 40}', status="pending"))
        db_session.add(ModelChangeSuggestion(
            model_id="m-a", change_type="tier_change", suggested_value="T0",
            current_value="T1", reason="方案A reason", confidence=0.8,
            based_on='{"score": 85}', status="pending"))
        await db_session.commit()
        return await dr.eval_usage_suggestions(status=None, limit=10)

    data = asyncio.run(_run())
    assert data["count"] == 1
    item = data["items"][0]
    assert item["model_id"] == "m-p3"
    assert item["status"] == "pending"


def test_usage_suggestions_run_endpoint(monkeypatch):
    import dashboard.api.eval as dr  # C1 拆分后: 评测端点在 api/eval.py
    calls = []

    async def _fake():
        calls.append(1)

    monkeypatch.setattr(dr, "_run_usage_feedback_task", _fake)
    res = asyncio.run(dr.eval_usage_suggestions_run())
    assert res["status"] == "started"
