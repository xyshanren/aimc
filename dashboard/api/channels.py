"""Dashboard 渠道 / 价格 / registry 端点 (C1 拆分自 dashboard/routes.py)"""


import html
import json
import logging
import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession
from db.engine import async_session_factory, get_session
from db import crud
from db.models import (
    Channel, Account, Promotion, UsageLog, PriceSnapshot,
    ModelRegistry, ModelGroup, ModelGroupMember,
    ModelCapabilitiesLog,
    CrossSourceDiscrepancy,
    RequestTranscript,
    SettingsRuntime,
    CooldownEvent,
    ModelChangeSuggestion, GroupChangeSuggestion,
    User, ApiKey,
)
from dashboard.group_members import (
    build_sibling_priority_map, default_priority, suggest_priority,
)
from gateway.group_rules import group_candidate_models


logger = logging.getLogger(__name__)


from dashboard.api.common import (  # noqa: F401
    _safe_json_list,
)


router = APIRouter()


def _channel_quirks_view(ch: Channel) -> list:
    """C3: 该渠道当前生效的怪癖 key 列表 (channel_quirks 注册表)"""
    from gateway.channel_quirks import active_quirks
    return active_quirks({
        "drop_params": ch.drop_params,
        "requires_reasoning_echo": ch.requires_reasoning_echo,
        "sanitize_tool_history": ch.sanitize_tool_history,
        "sanitize_message_reasoning": ch.sanitize_message_reasoning,
        "provider_type": ch.provider_type,
        "provider": ch.provider,
    })


@router.get("/api/channel-quirks")
async def get_channel_quirks():
    """C3: 渠道怪癖注册表目录 (key / stage / label)"""
    from gateway.channel_quirks import quirk_catalog
    items = quirk_catalog()
    return {"count": len(items), "items": items}


@router.get("/api/channels")
async def get_channels_status(session: AsyncSession = Depends(get_session)):
    """渠道状态列表 (P1-12: 加 api_base / api_style / supports_prompt_cache)"""
    stmt = select(Channel).order_by(Channel.provider)
    result = await session.execute(stmt)
    channels = result.scalars().all()

    return [
        {
            "id": ch.id,
            "name": ch.name,
            "provider": ch.provider,
            "status": ch.status,
            "priority": ch.priority,
            "base_url": ch.base_url,
            "api_base": ch.api_base,  # P1-12: 实际 base_url (覆盖 db.base_url)
            "api_style": ch.api_style or "openai",  # P1-12: openai / anthropic
            "supports_prompt_cache": ch.supports_prompt_cache,  # P1-12: 0/1
            "drop_params": ch.drop_params,  # P2-B: 需剥离的顶层参数 (JSON list / 逗号分隔)
            "auto_drop_params": ch.auto_drop_params,  # V4.8.7: 上游 400 自动学习
            # V6.x: 思考参数剥离开关 (1=请求侧剥离 thinking 字段, 默认开)
            "disable_thinking_pass_through": ch.disable_thinking_pass_through,
            # Phase B (2026-09-11): 思考注入开关 (1=proxy 注入 enable_thinking:false, 默认关)
            "disable_thinking_inject": ch.disable_thinking_inject,
            # C3: 生效的渠道怪癖 (channel_quirks 注册表)
            "quirks": _channel_quirks_view(ch),
            "accounts": len(ch.accounts),
            "active_accounts": len([a for a in ch.accounts if a.status == "active"]),
        }
        for ch in channels
    ]


@router.put("/api/channels/{channel_id}")
async def update_channel(channel_id: int, request: Request,
                        session: AsyncSession = Depends(get_session)):
    """P1-12 (2026-08-14): 编辑 channel 字段 (api_base / api_style / supports_prompt_cache / base_url / status / priority)

    Body (JSON, 全部可选):
    {
        "base_url": "...",                  # 默认 base_url
        "api_base": "...",                  # 实际 base_url (覆盖 base_url)
        "api_style": "openai" | "anthropic",
        "supports_prompt_cache": 0 | 1,
        "status": "active" | "disabled",
        "priority": 0,
        "drop_params": "reasoning_effort,max_tokens"  # P2-B: 逗号分隔或 JSON list
    }

    改完后调用 route_engine.invalidate_channel(channel_id) 让 router cache 立即刷新
    """
    from gateway.router import route_engine

    body = await request.json()

    ch = (await session.execute(
        select(Channel).where(Channel.id == channel_id)
    )).scalars().first()
    if not ch:
        raise HTTPException(status_code=404, detail=f"Channel {channel_id} not found")

    # 记录原值（用于 dashboard 显示 diff）
    before = {
        "base_url": ch.base_url,
        "api_base": ch.api_base,
        "api_style": ch.api_style,
        "supports_prompt_cache": ch.supports_prompt_cache,
        "status": ch.status,
        "priority": ch.priority,
        "drop_params": ch.drop_params,
        "auto_drop_params": ch.auto_drop_params,
        "disable_thinking_pass_through": ch.disable_thinking_pass_through,
        "disable_thinking_inject": ch.disable_thinking_inject,
    }

    # 更新字段
    allowed_fields = {"base_url", "api_base", "api_style", "supports_prompt_cache",
                      "status", "priority", "drop_params", "auto_drop_params",
                      "disable_thinking_pass_through", "disable_thinking_inject"}
    for field, value in body.items():
        if field in allowed_fields:
            setattr(ch, field, value)
    await session.commit()

    # P1-12 + P0-4: 触发 router cache 立即刷新 (不等 TTL)
    try:
        await route_engine.invalidate_channel(channel_id)
        logger.info(f"P1-12: channel {ch.name} ({channel_id}) 更新 + cache invalidated")
    except Exception as e:
        logger.warning(f"P1-12: invalidate_channel failed (non-fatal): {e}")

    after = {
        "base_url": ch.base_url,
        "api_base": ch.api_base,
        "api_style": ch.api_style,
        "supports_prompt_cache": ch.supports_prompt_cache,
        "status": ch.status,
        "priority": ch.priority,
        "drop_params": ch.drop_params,
        "auto_drop_params": ch.auto_drop_params,
        "disable_thinking_pass_through": ch.disable_thinking_pass_through,
        "disable_thinking_inject": ch.disable_thinking_inject,
    }
    return {"ok": True, "before": before, "after": after}


@router.get("/api/channels/active")
async def list_active_channels(session: AsyncSession = Depends(get_session)):
    """V4.6: 列出 active channels, 供 Dashboard 加账号表单的 provider 下拉选项."""
    rows = list((await session.execute(
        select(Channel).where(Channel.status == "active").order_by(Channel.provider)
    )).scalars().all())
    return {
        "count": len(rows),
        "channels": [
            {
                "id": ch.id,
                "provider": ch.provider,
                "name": ch.name,
            }
            for ch in rows
        ],
    }


@router.get("/api/prices")
async def get_prices(session: AsyncSession = Depends(get_session)):
    """当前价格列表"""
    stmt = (
        select(PriceSnapshot, Channel.name.label("channel_name"), Channel.provider)
        .join(Channel, PriceSnapshot.channel_id == Channel.id)
        .where(Channel.status == "active")
        .order_by(PriceSnapshot.input_price)
    )
    result = await session.execute(stmt)
    rows = result.all()

    return [
        {
            "id": row.PriceSnapshot.id,
            "channel_id": row.PriceSnapshot.channel_id,
            "channel_name": row.channel_name,
            "provider": row.provider,
            "model": row.PriceSnapshot.model,
            "price_type": row.PriceSnapshot.price_type,
            "time_range": row.PriceSnapshot.time_range,
            "input_price": row.PriceSnapshot.input_price,
            "output_price": row.PriceSnapshot.output_price,
            # 2026-10-25 价格表卡行内编辑 modal 需要 (向后兼容: 纯增字段)
            "cached_input_price": row.PriceSnapshot.cached_input_price,
            # 2026-10-26 严格 raw id 渠道 (siliconflow) 规范名行的上游映射,
            # 缺失会让路由把规范名裸发上游 (400 Model does not exist)
            "raw_model_id": row.PriceSnapshot.raw_model_id,
        }
        for row in rows
    ]


@router.get("/api/registry/models")
async def get_registry_models(session: AsyncSession = Depends(get_session)):
    """Phase 2.9: 列出 model_registry (25 个 model 只读)

    跟 model_cards (43 张) 双轨 (B 方案, model_id soft join)
    """
    rows = list((await session.execute(
        select(ModelRegistry).order_by(ModelRegistry.family, ModelRegistry.tier, ModelRegistry.model_id)
    )).scalars().all())
    return {
        "count": len(rows),
        "models": [
            {
                "model_id": r.model_id,
                "family": r.family,
                "display_name": r.display_name,
                "tier": r.tier,
                "capabilities": _safe_json_list(r.capabilities),
                "context_length": r.context_length,
                "modality": r.modality,
                "is_open_source": bool(r.is_open_source),
                "release_date": r.release_date,
                "status": r.status,
            }
            for r in rows
        ],
    }


@router.get("/api/registry/groups")
async def get_registry_groups(session: AsyncSession = Depends(get_session)):
    """Phase 2.9: 列出 model_group + members + 候选模型 (只读)

    P1-2: 仅显示 is_active=1 的成员. 出组的 model 仍在表里 (审计),
    但 UI/路由不出现, 避免误导运维/路由命中 deprecated 模型.

    V6.17d: 每个组额外返回 **candidates** (可加进来的模型) 与
    suggested_priority —— 候选按组定义 (tier / capabilities / min_context /
    require_vision) + 策展 tier 白名单算, 与路由层同源 (gateway/group_rules),
    不再由前端硬编码 → 不会选到"加进去路由也会跳过"的死成员。
    """
    groups = list((await session.execute(
        select(ModelGroup).order_by(ModelGroup.sort_order)
    )).scalars().all())
    all_members = list((await session.execute(
        select(ModelGroupMember)
    )).scalars().all())
    registry_rows = list((await session.execute(
        select(ModelRegistry)
    )).scalars().all())

    # 倒排 member by group_id (仅活跃成员进 UI)
    members_by_group: dict[str, list] = {}
    for m in all_members:
        if m.is_active != 1:
            continue
        members_by_group.setdefault(m.group_id, []).append({
            "model_id": m.model_id,
            "priority": m.priority,
        })

    group_payloads = []
    for g in groups:
        group_members = [m for m in all_members if m.group_id == g.group_id]
        active_ids = [m.model_id for m in group_members if m.is_active == 1]
        sibling_map = build_sibling_priority_map(group_members)
        active_prios = [m.priority for m in group_members if m.is_active == 1]

        candidates = group_candidate_models(g, registry_rows, active_ids)
        for c in candidates:
            c["suggested_priority"] = suggest_priority(
                c["model_id"], sibling_map, active_prios)

        group_payloads.append({
            "group_id": g.group_id,
            "display_name": g.display_name,
            "tier": g.tier,
            "capabilities": _safe_json_list(g.capabilities),
            "min_context": g.min_context,
            "require_vision": bool(g.require_vision),
            "strategy": g.strategy,
            "fallback_group": g.fallback_group,
            "enabled": bool(g.enabled),
            "members": members_by_group.get(g.group_id, []),
            "candidates": candidates,
            "suggested_priority": default_priority(active_prios),
        })

    return {
        "group_count": len(groups),
        "member_count": sum(len(v) for v in members_by_group.values()),
        "groups": group_payloads,
    }
