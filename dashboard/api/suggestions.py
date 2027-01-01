"""Dashboard 建议中心 / 价行建议端点 (C1 拆分自 dashboard/routes.py)"""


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


router = APIRouter()


@router.get("/api/suggestions")
async def get_suggestions(
    status: str = "pending",
    suggestion_type: str = "all",  # "model" / "group" / "all"
    session: AsyncSession = Depends(get_session),
):
    """方案 A (2026-08-14): 模型/分组 建议列表

    Query params:
    - status: pending / approved / rejected / applied (default pending)
    - suggestion_type: model / group / all (default all)
    """
    result = {"model": [], "group": []}

    if suggestion_type in ("model", "all"):
        m_stmt = (
            select(ModelChangeSuggestion)
            .where(ModelChangeSuggestion.status == status)
            .order_by(ModelChangeSuggestion.confidence.desc())
        )
        model_rows = (await session.execute(m_stmt)).scalars().all()
        result["model"] = [
            {
                "id": m.id,
                "model_id": m.model_id,
                "change_type": m.change_type,
                "suggested_value": m.suggested_value,
                "current_value": m.current_value,
                "reason": m.reason,
                "confidence": m.confidence,
                "based_on": json.loads(m.based_on) if m.based_on else None,
                "status": m.status,
                "created_at": m.created_at.isoformat() if m.created_at else None,
                "reviewed_at": m.reviewed_at.isoformat() if m.reviewed_at else None,
                "reviewed_by": m.reviewed_by,
                "applied_at": m.applied_at.isoformat() if m.applied_at else None,
            }
            for m in model_rows
        ]

    if suggestion_type in ("group", "all"):
        g_stmt = (
            select(GroupChangeSuggestion)
            .where(GroupChangeSuggestion.status == status)
            .order_by(GroupChangeSuggestion.confidence.desc())
        )
        group_rows = (await session.execute(g_stmt)).scalars().all()
        result["group"] = [
            {
                "id": g.id,
                "group_id": g.group_id,
                "change_type": g.change_type,
                "target_groups": g.target_groups,
                "suggested_config": g.suggested_config,
                "reason": g.reason,
                "confidence": g.confidence,
                "based_on": json.loads(g.based_on) if g.based_on else None,
                "status": g.status,
                "created_at": g.created_at.isoformat() if g.created_at else None,
                "reviewed_at": g.reviewed_at.isoformat() if g.reviewed_at else None,
                "reviewed_by": g.reviewed_by,
                "applied_at": g.applied_at.isoformat() if g.applied_at else None,
            }
            for g in group_rows
        ]

    return result


@router.get("/api/suggestions/unified")
async def get_unified_suggestions(
    status: str = Query("pending", description="pending / approved / rejected / applied"),
    source: str = Query("all", description="all / model / group / price / promotion / capability"),
    limit: int = Query(200, ge=1, le=500),
    session: AsyncSession = Depends(get_session),
):
    """统一建议列表: model / group / price / promotion / capability 五源归一"""
    from dashboard.suggestions_unified import list_unified
    try:
        items = await list_unified(session, status=status, source=source, limit=limit)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"count": len(items), "items": items}


@router.post("/api/suggestions/unified/{source}/{suggestion_id}/approve")
async def approve_unified_suggestion(
    source: str,
    suggestion_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """统一批准: model/group → approved (待「一键应用」);
    price/promotion/capability → 立即生效 (写价行 / 入 promotions / 应用能力变更)
    """
    from dashboard.suggestions_unified import (
        approve_unified, SOURCE_PRICE, PromotionParseError,
    )
    body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
    reviewed_by = body.get("reviewed_by", "dashboard")
    try:
        res = await approve_unified(session, source, suggestion_id, reviewed_by)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except PromotionParseError as e:
        raise HTTPException(status_code=500, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if source == SOURCE_PRICE and res.get("applied"):
        try:
            from gateway.router import route_engine
            await route_engine.invalidate_price(res["channel_id"])
            res["cache_refreshed"] = True
        except Exception as e:
            logger.warning("价行建议批准后刷路由缓存失败: id=%s err=%s", suggestion_id, e)
    return res


@router.post("/api/suggestions/unified/{source}/{suggestion_id}/reject")
async def reject_unified_suggestion(
    source: str,
    suggestion_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """统一拒绝 (只标记, 不动任何表数据)"""
    from dashboard.suggestions_unified import reject_unified
    body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
    reviewed_by = body.get("reviewed_by", "dashboard")
    note = body.get("note")
    try:
        return await reject_unified(session, source, suggestion_id, reviewed_by, note)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/api/suggestions/{suggestion_type}/{suggestion_id}/approve")
async def approve_suggestion(
    suggestion_type: str,  # "model" / "group"
    suggestion_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """方案 A (2026-08-14): 批准单条建议

    Body: {"reviewed_by": "username"}
    改 status='pending' -> 'approved' (后续 apply_suggestions.py 跑会真正改 db)
    """
    body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
    reviewed_by = body.get("reviewed_by", "dashboard")

    model_cls = ModelChangeSuggestion if suggestion_type == "model" else GroupChangeSuggestion
    s = (await session.execute(
        select(model_cls).where(model_cls.id == suggestion_id)
    )).scalars().first()
    if not s:
        raise HTTPException(status_code=404, detail=f"{suggestion_type} suggestion {suggestion_id} not found")
    if s.status != "pending":
        raise HTTPException(status_code=400, detail=f"建议当前 status='{s.status}', 只能批准 pending")

    s.status = "approved"
    s.reviewed_at = datetime.now()
    s.reviewed_by = reviewed_by
    await session.commit()
    return {"ok": True, "id": suggestion_id, "status": "approved"}


@router.post("/api/suggestions/{suggestion_type}/{suggestion_id}/reject")
async def reject_suggestion(
    suggestion_type: str,
    suggestion_id: int,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """方案 A (2026-08-14): 拒绝单条建议"""
    body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
    reviewed_by = body.get("reviewed_by", "dashboard")

    model_cls = ModelChangeSuggestion if suggestion_type == "model" else GroupChangeSuggestion
    s = (await session.execute(
        select(model_cls).where(model_cls.id == suggestion_id)
    )).scalars().first()
    if not s:
        raise HTTPException(status_code=404, detail=f"{suggestion_type} suggestion {suggestion_id} not found")

    s.status = "rejected"
    s.reviewed_at = datetime.now()
    s.reviewed_by = reviewed_by
    await session.commit()
    return {"ok": True, "id": suggestion_id, "status": "rejected"}


@router.post("/api/suggestions/apply-all")
async def apply_all_approved_suggestions(
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """方案 A (2026-08-14): 触发 apply_suggestions.py (server-side 跑)

    Body: {"min_confidence": 0.5, "reviewed_by": "username"}
    内部: 读 approved 建议, 直接 UPDATE db, 写 applied_at
    """
    from scripts.apply_suggestions import apply_model_suggestion, apply_group_suggestion

    body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
    min_conf = body.get("min_confidence", 0.0)
    reviewed_by = body.get("reviewed_by", "dashboard_apply")

    n_model = n_group = 0
    skipped: list[str] = []
    errors = []

    m_stmt = (
        select(ModelChangeSuggestion)
        .where(ModelChangeSuggestion.status == "approved")
        .where(ModelChangeSuggestion.confidence >= min_conf)
    )
    for s in (await session.execute(m_stmt)).scalars().all():
        try:
            result = await apply_model_suggestion(session, s, apply=True)
            if result.startswith("SKIP"):
                # 什么都没改 (组已不存在 / 已非活跃成员): 保持 approved 待人工处理。
                # 2026-12-09 fix: 此前无条件标 applied → 成员没出组却显示"已应用",
                # 下轮周建议发现它仍是活跃成员又生成同一条 (批准/应用完还在列表里)
                skipped.append(f"model {s.id}: {result}")
                continue
            s.applied_at = datetime.now()
            s.status = "applied"
            s.reviewed_by = reviewed_by
            n_model += 1
        except Exception as e:
            errors.append(f"model {s.id}: {e}")

    g_stmt = (
        select(GroupChangeSuggestion)
        .where(GroupChangeSuggestion.status == "approved")
        .where(GroupChangeSuggestion.confidence >= min_conf)
    )
    for s in (await session.execute(g_stmt)).scalars().all():
        try:
            cmds = await apply_group_suggestion(session, s, apply=True)
            if cmds and all(c.startswith("SKIP") for c in cmds):
                skipped.append(f"group {s.id}: {cmds[0]}")
                continue
            s.applied_at = datetime.now()
            s.status = "applied"
            s.reviewed_by = reviewed_by
            n_group += 1
        except Exception as e:
            errors.append(f"group {s.id}: {e}")

    await session.commit()
    if n_model or n_group:
        # 组成员/tier 已改 → 立即刷新路由缓存 (其他配置写端点同款; 不刷则最长
        # route_refresh_interval 内路由仍按旧成员走, agent 评测建议也会读到旧 tier)
        from gateway.router import route_engine
        await route_engine.refresh_cache()
    return {
        "ok": True,
        "applied_model": n_model,
        "applied_group": n_group,
        "skipped": skipped,
        "errors": errors,
    }


@router.get("/api/price-suggestions")
async def get_price_suggestions(
    status: str = Query("pending", description="pending / approved / rejected"),
    limit: int = Query(100, ge=1, le=500),
    session: AsyncSession = Depends(get_session),
):
    """列出价行建议 (默认 pending), 带渠道名, 供看板审批"""
    from db import price_suggestions as ps

    rows = await ps.list_suggestions(session, status=status, limit=limit)
    items = [
        {
            "id": sug.id,
            "channel_id": sug.channel_id,
            "channel_name": channel_name,
            "model": sug.model,
            "raw_model_id": sug.raw_model_id,
            "price_type": sug.price_type,
            "time_range": sug.time_range,
            "input_price": sug.input_price,
            "output_price": sug.output_price,
            "old_input_price": sug.old_input_price,
            "old_output_price": sug.old_output_price,
            "source": sug.source,
            "confidence": sug.confidence,
            "status": sug.status,
            "created_at": sug.created_at.isoformat() if sug.created_at else None,
        }
        for sug, channel_name in rows
    ]
    return {"count": len(items), "items": items}


@router.post("/api/price-suggestions/{suggestion_id}/approve")
async def approve_price_suggestion(
    suggestion_id: int,
    session: AsyncSession = Depends(get_session),
):
    """批准价行建议 → 写 price_snapshots + 精准刷该渠道路由缓存"""
    from db import price_suggestions as ps

    row, applied = await ps.approve_suggestion(session, suggestion_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Price suggestion {suggestion_id} not found")
    await session.commit()

    refreshed = False
    if applied:
        try:
            from gateway.router import route_engine
            await route_engine.invalidate_price(row.channel_id)
            refreshed = True
        except Exception as e:
            logger.warning("价行建议批准后刷路由缓存失败: id=%s err=%s", suggestion_id, e)

    return {
        "status": row.status,
        "id": row.id,
        "model": row.model,
        "channel_id": row.channel_id,
        "cache_refreshed": refreshed,
    }


@router.post("/api/price-suggestions/{suggestion_id}/reject")
async def reject_price_suggestion(
    suggestion_id: int,
    session: AsyncSession = Depends(get_session),
):
    """拒绝价行建议 (只标记, 不动价行)"""
    from db import price_suggestions as ps

    row = await ps.reject_suggestion(session, suggestion_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Price suggestion {suggestion_id} not found")
    await session.commit()
    return {"status": row.status, "id": row.id, "model": row.model}
