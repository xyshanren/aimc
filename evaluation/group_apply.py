"""P2 入组闭环 — 评测报告 → 按建议预填 → 人工确认后入组

定位: P1 出了定级建议 (tier + group), P2 把"照建议改"这条路径产品化,
但 **不自动改组**: 
1. build_plan() 只读, 产出预填值 + 预检清单 (registry 是否 active / 是否有价行可路由 /
   是否已是成员 / priority 建议值);
2. apply_plan() 才写库, 且必须由人在 UI 上点确认 (前端先 GET 预检再 POST 写);
3. 写后刷路由缓存 (tier 与成员都影响组路由缓存, 统一走全量 refresh_cache)。

关键坑 (来自历史事故, 预检里逐条挡):
- registry 行 status != 'active' → 组路由直接跳过该模型 (成员表里有它也不参选),
  所以入组前必须确认 registry 是 active (否则"入组了却没反应");
- 没有价行 (不可路由) 的模型入组也选不到 → 预检标红;
- 同 model_id 的软删行走"复活"分支并保留原 priority (与方案A/组员管理惯例一致);
- priority 建议值走 dashboard.group_members.resolve_add_priority
  (显式 > 同族继承 > 队尾 +5), 不自己另算一套。
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dashboard.group_members import resolve_add_priority
from db.models import ModelEvalRun, ModelGroup, ModelGroupMember, ModelRegistry
from evaluation.scoring import TIER_ORDER

logger = logging.getLogger(__name__)

ADDED_BY = "eval-apply"   # 成员审计字段: 与 manual / manual-curation / dashboard:* 并列


class PlanError(Exception):
    """入组预检/应用的可预期错误 (路由层转 4xx)."""


async def _load_run(session: AsyncSession, run_id: int) -> ModelEvalRun:
    run = (await session.execute(
        select(ModelEvalRun).where(ModelEvalRun.id == run_id)
    )).scalar_one_or_none()
    if run is None:
        raise PlanError(f"评测记录 {run_id} 不存在")
    if run.status != "completed":
        raise PlanError(f"评测记录 {run_id} 状态为 {run.status}, 无有效定级建议")
    if not run.group:
        raise PlanError(f"评测记录 {run_id} 没有组建议")
    return run


async def build_plan(session: AsyncSession, run_id: int,
                     group: Optional[str] = None,
                     tier: Optional[str] = None) -> dict:
    """只读预检: 预填值 + 检查清单. 不写库.

    Args:
        group/tier: 允许前端临时改目标 (默认用评测建议值)
    """
    from gateway.router import route_engine

    run = await _load_run(session, run_id)
    target_group = group or run.group
    target_tier = tier or run.tier

    reg = (await session.execute(
        select(ModelRegistry).where(ModelRegistry.model_id == run.model)
    )).scalar_one_or_none()

    member_rows = list((await session.execute(
        select(ModelGroupMember).where(ModelGroupMember.model_id == run.model)
    )).scalars().all())
    active_groups = [m.group_id for m in member_rows if m.is_active == 1]
    target_row = next((m for m in member_rows if m.group_id == target_group), None)

    group_exists = (await session.execute(
        select(ModelGroup).where(ModelGroup.group_id == target_group)
    )).scalar_one_or_none() is not None

    routable = run.model in set(route_engine.get_available_models())

    # priority 预填: 已有行 (含软删) 保留原值; 否则按组内惯例推算
    if target_row is not None and target_row.priority is not None:
        priority = int(target_row.priority)
        priority_source = "existing_row"
    else:
        priority = await resolve_add_priority(session, target_group, run.model)
        priority_source = "group_convention"

    checks: list[dict] = []

    def add(key: str, ok: bool, detail: str, blocking: bool = True) -> None:
        checks.append({"key": key, "ok": ok, "detail": detail, "blocking": blocking})

    if reg is None:
        add("registry", False, f"registry 无 {run.model} 行 — 需先建 registry 条目")
    elif reg.status != "active":
        add("registry", False,
            f"registry 状态为 {reg.status} — 组路由会直接跳过它, 入组前须激活 (勾选激活)")
    else:
        add("registry", True, "registry 存在且 active")

    add("routable", routable,
        "有价行, 可路由" if routable else "无任何价行 — 入组后也选不到, 先补价行")

    add("group_exists", group_exists,
        f"组 {target_group} 存在" if group_exists else f"组 {target_group} 不存在")

    if target_row is not None and target_row.is_active == 1:
        add("membership", False, f"已是 {target_group} 活跃成员 (priority={target_row.priority}) — 无需入组")
    elif target_row is not None:
        add("membership", True,
            f"{target_group} 有软删行 (原 priority={target_row.priority}) — 将复活并保留原 priority")
    else:
        add("membership", True, f"尚非 {target_group} 成员 — 将新增")

    warnings: list[str] = []
    if run.confidence and run.confidence != "high":
        warnings.append(f"评测置信度 {run.confidence} — 建议先补测再入组")
    if target_tier and reg and target_tier != reg.tier:
        warnings.append(f"tier 将从 {reg.tier} 改为 {target_tier} (评测定级)")
    if not routable:
        warnings.append("无价行: 入组不会生效, 建议先在价格表补行")

    ready = all(c["ok"] for c in checks if c["blocking"])
    return {
        "run_id": run.id,
        "model": run.model,
        "bank_version": run.bank_version,
        "suggested": {"tier": run.tier, "group": run.group, "confidence": run.confidence,
                      "total_score": run.total_score},
        "current": {
            "tier": reg.tier if reg else None,
            "registry_status": reg.status if reg else None,
            "active_groups": active_groups,
        },
        "prefill": {"tier": target_tier, "group": target_group,
                    "priority": priority, "priority_source": priority_source},
        "checks": checks,
        "warnings": warnings,
        "ready": ready,
    }


async def apply_plan(session: AsyncSession, run_id: int,
                     group: Optional[str] = None,
                     tier: Optional[str] = None,
                     priority: Optional[int] = None,
                     activate_registry: bool = False) -> dict:
    """人工确认后写库: 改 tier (可选) + 入组 (新增/复活) + 刷路由缓存.

    幂等: 已是活跃成员 → member_action="already_member", 不重复写。
    """
    from gateway.router import route_engine

    run = await _load_run(session, run_id)
    target_group = group or run.group
    target_tier = tier or run.tier
    if target_tier and target_tier not in TIER_ORDER:
        raise PlanError(f"非法 tier: {target_tier} (合法: {TIER_ORDER})")

    reg = (await session.execute(
        select(ModelRegistry).where(ModelRegistry.model_id == run.model)
    )).scalar_one_or_none()
    if reg is None:
        raise PlanError(f"registry 无 {run.model} 行, 无法入组")
    if reg.status != "active":
        if not activate_registry:
            raise PlanError(f"registry 状态为 {reg.status}, 需显式勾选激活后才能入组")
        reg.status = "active"
        logger.info("P2: 激活 registry %s (status→active)", run.model)

    tier_changed = False
    if target_tier and reg.tier != target_tier:
        old = reg.tier
        reg.tier = target_tier
        tier_changed = True
        logger.info("P2: %s tier %s → %s (评测 run_id=%s)", run.model, old, target_tier, run_id)

    row = (await session.execute(
        select(ModelGroupMember).where(
            ModelGroupMember.group_id == target_group,
            ModelGroupMember.model_id == run.model,
        )
    )).scalar_one_or_none()

    member_action = "already_member"
    final_priority: Optional[int] = None
    if row is None:
        final_priority = priority if priority is not None else await resolve_add_priority(
            session, target_group, run.model)
        session.add(ModelGroupMember(
            group_id=target_group, model_id=run.model, priority=int(final_priority),
            weight=1.0, added_by=ADDED_BY, created_at=datetime.now(), is_active=1,
        ))
        member_action = "inserted"
    elif row.is_active != 1:
        row.is_active = 1
        row.removed_at = None
        row.removed_reason = None
        row.removed_by = None
        if priority is not None:
            row.priority = int(priority)
        final_priority = row.priority
        member_action = "reactivated"
    else:
        final_priority = row.priority

    await session.commit()

    cache_refreshed = False
    if member_action != "already_member" or tier_changed:
        try:
            # tier 与成员都进组路由缓存, 统一全量刷新最稳 (单组 invalidate 覆盖不到 tier 变化)
            await route_engine.refresh_cache()
            cache_refreshed = True
        except Exception as e:  # noqa: BLE001 — 缓存刷新失败不该回滚已写的库
            logger.warning("P2: 入组后刷路由缓存失败 (60s TTL 会自愈): %s", e)

    return {
        "status": "applied",
        "run_id": run.id,
        "model": run.model,
        "group": target_group,
        "tier": reg.tier,
        "tier_changed": tier_changed,
        "member_action": member_action,
        "priority": final_priority,
        "registry_activated": reg.status == "active",
        "cache_refreshed": cache_refreshed,
    }
