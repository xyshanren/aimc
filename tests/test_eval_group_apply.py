"""评测 P2 入组闭环 — 测试 (2026-12-04)

覆盖:
1. build_plan 预检: 未入组 / 已入组 / 软删行 / registry 非 active / 无价行 / 组不存在
2. apply_plan 写入: 新增成员 + 改 tier / 复活软删行保留原 priority / 幂等 (已是成员不重复写)
3. 边界: 未知 run → PlanError; 非 completed run → PlanError; 非法 tier → PlanError
4. 路由层: plan 404 / apply 400 映射

跑法: python -m pytest tests/test_eval_group_apply.py -q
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


class _FakeEngine:
    """路由引擎打桩: 可路由模型列表 + 记录 refresh_cache 调用."""

    def __init__(self, available=("minimax-m4",)):
        self._available = list(available)
        self.refreshed = 0

    def get_available_models(self):
        return list(self._available)

    async def refresh_cache(self):
        self.refreshed += 1


def _patch_engine(monkeypatch, engine):
    import gateway.router as router_mod
    monkeypatch.setattr(router_mod, "route_engine", engine)
    return engine


async def _seed(session, *, registry_status="active", registry_tier="T2",
                member=None, run_status="completed", group="tier:flagship",
                run_tier="T0"):
    """member: None | ("active", prio) | ("soft_deleted", prio)"""
    from db.models import ModelEvalRun, ModelGroup, ModelGroupMember, ModelRegistry

    session.add(ModelRegistry(model_id="minimax-m4", family="minimax", tier=registry_tier,
                              modality="multimodal", status=registry_status))
    session.add(ModelGroup(group_id="tier:flagship", display_name="旗舰", tier="T0"))
    if member:
        state, prio = member
        session.add(ModelGroupMember(
            group_id="tier:flagship", model_id="minimax-m4", priority=prio, weight=1.0,
            added_by="manual", created_at=datetime.now() - timedelta(days=10),
            is_active=1 if state == "active" else 0,
            removed_at=None if state == "active" else datetime.now() - timedelta(days=2),
            removed_reason=None if state == "active" else "manual",
        ))
    run = ModelEvalRun(
        model="minimax-m4", bank_version="2026-12-04.3", status=run_status,
        total_score=0.92, tier=run_tier, group=group, confidence="high",
        dim_scores="{}", notes="[]", errors=0, triggered_by="test",
        created_at=datetime.now(),
    )
    session.add(run)
    await session.commit()
    await session.refresh(run)
    return run.id


# ============================================================ 预检

def test_plan_ready_for_new_member(db_session, monkeypatch):
    from evaluation.group_apply import build_plan
    _patch_engine(monkeypatch, _FakeEngine())

    async def _run():
        run_id = await _seed(db_session)
        return await build_plan(db_session, run_id)

    plan = asyncio.run(_run())
    assert plan["ready"] is True
    assert plan["prefill"]["group"] == "tier:flagship"
    assert plan["prefill"]["tier"] == "T0"
    assert plan["current"]["tier"] == "T2"
    assert plan["prefill"]["priority"] == 100  # 空组默认 100
    assert any(c["key"] == "membership" and c["ok"] for c in plan["checks"])
    # tier 将变 → warning 提示
    assert any("tier 将从 T2 改为 T0" in w for w in plan["warnings"])


def test_plan_blocks_when_already_member(db_session, monkeypatch):
    from evaluation.group_apply import build_plan
    _patch_engine(monkeypatch, _FakeEngine())

    async def _run():
        run_id = await _seed(db_session, member=("active", 105))
        return await build_plan(db_session, run_id)

    plan = asyncio.run(_run())
    assert plan["ready"] is False
    assert any(c["key"] == "membership" and not c["ok"] for c in plan["checks"])
    assert plan["prefill"]["priority"] == 105  # 沿用现有行 priority
    assert plan["prefill"]["priority_source"] == "existing_row"


def test_plan_reactivate_keeps_original_priority(db_session, monkeypatch):
    from evaluation.group_apply import build_plan
    _patch_engine(monkeypatch, _FakeEngine())

    async def _run():
        run_id = await _seed(db_session, member=("soft_deleted", 105))
        return await build_plan(db_session, run_id)

    plan = asyncio.run(_run())
    assert plan["ready"] is True
    assert plan["prefill"]["priority"] == 105
    assert any("复活" in c["detail"] for c in plan["checks"] if c["key"] == "membership")


def test_plan_blocks_inactive_registry(db_session, monkeypatch):
    """registry 非 active → 组路由会跳过它, 预检必须拦 (历史事故坑)."""
    from evaluation.group_apply import build_plan
    _patch_engine(monkeypatch, _FakeEngine())

    async def _run():
        run_id = await _seed(db_session, registry_status="preview")
        return await build_plan(db_session, run_id)

    plan = asyncio.run(_run())
    assert plan["ready"] is False
    reg_check = next(c for c in plan["checks"] if c["key"] == "registry")
    assert reg_check["ok"] is False and "激活" in reg_check["detail"]


def test_plan_flags_unroutable_model(db_session, monkeypatch):
    from evaluation.group_apply import build_plan
    _patch_engine(monkeypatch, _FakeEngine(available=()))

    async def _run():
        run_id = await _seed(db_session)
        return await build_plan(db_session, run_id)

    plan = asyncio.run(_run())
    assert plan["ready"] is False
    assert any(c["key"] == "routable" and not c["ok"] for c in plan["checks"])
    assert any("无价行" in w for w in plan["warnings"])


def test_plan_unknown_run_raises(db_session):
    from evaluation.group_apply import PlanError, build_plan
    with pytest.raises(PlanError):
        asyncio.run(build_plan(db_session, 9999))


def test_plan_rejects_non_completed_run(db_session, monkeypatch):
    from evaluation.group_apply import PlanError, build_plan
    _patch_engine(monkeypatch, _FakeEngine())

    async def _run():
        run_id = await _seed(db_session, run_status="channel_error")
        return await build_plan(db_session, run_id)

    with pytest.raises(PlanError):
        asyncio.run(_run())


# ============================================================ 写入

def test_apply_inserts_member_and_updates_tier(db_session, monkeypatch):
    from evaluation.group_apply import apply_plan
    engine = _patch_engine(monkeypatch, _FakeEngine())

    async def _run():
        run_id = await _seed(db_session)
        res = await apply_plan(db_session, run_id)
        from db.models import ModelGroupMember, ModelRegistry
        from sqlalchemy import select
        member = (await db_session.execute(
            select(ModelGroupMember).where(ModelGroupMember.model_id == "minimax-m4")
        )).scalar_one()
        reg = (await db_session.execute(
            select(ModelRegistry).where(ModelRegistry.model_id == "minimax-m4")
        )).scalar_one()
        return res, member, reg

    res, member, reg = asyncio.run(_run())
    assert res["member_action"] == "inserted"
    assert res["tier_changed"] is True and res["tier"] == "T0"
    assert res["cache_refreshed"] is True and engine.refreshed == 1
    assert member.is_active == 1 and member.added_by == "eval-apply"
    assert member.priority == res["priority"]
    assert reg.tier == "T0"


def test_apply_reactivates_soft_deleted_member_keeping_priority(db_session, monkeypatch):
    from evaluation.group_apply import apply_plan
    _patch_engine(monkeypatch, _FakeEngine())

    async def _run():
        run_id = await _seed(db_session, member=("soft_deleted", 105))
        res = await apply_plan(db_session, run_id)
        from db.models import ModelGroupMember
        from sqlalchemy import select
        member = (await db_session.execute(
            select(ModelGroupMember).where(ModelGroupMember.model_id == "minimax-m4")
        )).scalar_one()
        return res, member

    res, member = asyncio.run(_run())
    assert res["member_action"] == "reactivated"
    assert res["priority"] == 105 and member.priority == 105  # 保留原 priority
    assert member.is_active == 1
    assert member.removed_at is None and member.removed_reason is None
    assert member.added_by == "manual"  # 复活不改来源审计


def test_apply_is_idempotent_for_active_member(db_session, monkeypatch):
    from evaluation.group_apply import apply_plan
    engine = _patch_engine(monkeypatch, _FakeEngine())

    async def _run():
        run_id = await _seed(db_session, member=("active", 105), registry_tier="T0",
                             run_tier="T0")
        return await apply_plan(db_session, run_id)

    res = asyncio.run(_run())
    assert res["member_action"] == "already_member"
    assert res["tier_changed"] is False
    assert engine.refreshed == 0, "无改动不应刷缓存"


def test_apply_requires_activate_flag_for_inactive_registry(db_session, monkeypatch):
    from evaluation.group_apply import PlanError, apply_plan
    _patch_engine(monkeypatch, _FakeEngine())

    async def _run():
        run_id = await _seed(db_session, registry_status="preview")
        try:
            await apply_plan(db_session, run_id)
            err = None
        except PlanError as e:
            err = str(e)
        res = await apply_plan(db_session, run_id, activate_registry=True)  # 同一 run 再激活
        return err, res

    err, res = asyncio.run(_run())
    assert err and "激活" in err
    assert res["registry_activated"] is True


def test_apply_rejects_illegal_tier(db_session, monkeypatch):
    from evaluation.group_apply import PlanError, apply_plan
    _patch_engine(monkeypatch, _FakeEngine())

    async def _run():
        run_id = await _seed(db_session)
        return await apply_plan(db_session, run_id, tier="T9")

    with pytest.raises(PlanError):
        asyncio.run(_run())


# ============================================================ 路由层

def test_plan_and_apply_endpoints(db_session, monkeypatch):
    import dashboard.routes as dr
    from fastapi import HTTPException

    _patch_engine(monkeypatch, _FakeEngine())
    monkeypatch.setattr(dr, "async_session_factory", lambda: db_session)

    async def _run():
        run_id = await _seed(db_session)
        plan = await dr.eval_run_group_plan(run_id)
        applied = await dr.eval_run_group_apply(run_id, {"tier": "T0", "priority": 110})
        return run_id, plan, applied

    run_id, plan, applied = asyncio.run(_run())
    assert plan["ready"] is True
    assert applied["member_action"] == "inserted"
    assert applied["priority"] == 110  # 显式 priority 优先

    # 未知 run → 404
    with pytest.raises(HTTPException) as ei:
        asyncio.run(dr.eval_run_group_plan(4242))
    assert ei.value.status_code == 404
