"""建议中心多源统合 (V6.x 2026-12-31)

把三类建议表归一成统一条目, 供看板「建议中心」一个列表审阅 + 统一 approve/reject 入口:

  source=model  model_change_suggestions  (周规则 tier_change/add_to_group/remove_from_group;
                                           intel_auto 护栏; model_absence 上游消失; usage_feedback 用量回流)
  source=group  group_change_suggestions  (周规则 create/merge/delete/rename)
  source=price  price_change_suggestions  (intel pricing_writer; approve 即写价行并刷路由缓存)

各源原端点保留 (向后兼容); 看板建议中心改读 /api/suggestions/unified。
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Optional

from sqlalchemy import select

from db.models import (
    GroupChangeSuggestion,
    ModelChangeSuggestion,
    PriceChangeSuggestion,
    Channel,
)

SOURCE_MODEL = "model"
SOURCE_GROUP = "group"
SOURCE_PRICE = "price"
ALL_SOURCES = (SOURCE_MODEL, SOURCE_GROUP, SOURCE_PRICE)

APPLY_MODE_TWO_STEP = "approve_then_apply"     # model/group: 批准后需「一键应用」
APPLY_MODE_IMMEDIATE = "approve_applies_now"   # price: 批准即写价行 + 刷路由缓存


def _parse_json(raw) -> dict:
    if not raw:
        return {}
    try:
        d = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def _origin(based_on_raw) -> str:
    """建议来源标签 (看板展示用): usage_feedback / intel_auto / model_absence / weekly / manual"""
    d = _parse_json(based_on_raw)
    if d.get("source"):
        return str(d["source"])
    rule = str(d.get("rule") or "")
    if rule == "intel_auto_guardrail":
        return "intel_auto"
    if rule == "upstream_model_missing":
        return "model_absence"
    if rule:
        return "weekly"
    return "manual"


def _iso(dt) -> Optional[str]:
    return dt.isoformat() if dt else None


def _model_change_text(m: ModelChangeSuggestion) -> str:
    if m.change_type == "remove_from_group":
        return "移出 " + (m.suggested_value or m.current_value or "—")
    if m.change_type == "add_to_group":
        return "加入 " + (m.suggested_value or "—")
    cur, nxt = m.current_value or "—", m.suggested_value or "—"
    return nxt if cur == nxt else f"{cur} → {nxt}"


def _price_change_text(p: PriceChangeSuggestion, channel_name: Optional[str]) -> str:
    def _p(v):
        return "—" if v is None else f"{v:g}"
    old = f"{_p(p.old_input_price)}/{_p(p.old_output_price)}"
    new = f"{_p(p.input_price)}/{_p(p.output_price)}"
    return f"{channel_name or 'ch?'} · {p.model} [{p.price_type}/{p.time_range}] {old} → {new}"


async def list_unified(session, status: str = "pending", source: str = "all",
                       limit: int = 200) -> list[dict]:
    """三类建议归一列表 (按 confidence 降序, created_at 降序)"""
    if source not in ("all",) + ALL_SOURCES:
        raise ValueError(f"unknown source: {source}")
    items: list[dict] = []

    if source in ("all", SOURCE_MODEL):
        rows = (await session.execute(
            select(ModelChangeSuggestion)
            .where(ModelChangeSuggestion.status == status)
            .order_by(ModelChangeSuggestion.confidence.desc())
        )).scalars().all()
        for m in rows[:limit]:
            items.append({
                "source": SOURCE_MODEL,
                "id": m.id,
                "change_type": m.change_type,
                "target": m.model_id,
                "title": m.model_id,
                "detail": _model_change_text(m),
                "current_value": m.current_value,
                "suggested_value": m.suggested_value,
                "reason": m.reason,
                "confidence": m.confidence,
                "origin": _origin(m.based_on),
                "status": m.status,
                "apply_mode": APPLY_MODE_TWO_STEP,
                "created_at": _iso(m.created_at),
                "reviewed_at": _iso(m.reviewed_at),
                "applied_at": _iso(m.applied_at),
            })

    if source in ("all", SOURCE_GROUP):
        rows = (await session.execute(
            select(GroupChangeSuggestion)
            .where(GroupChangeSuggestion.status == status)
            .order_by(GroupChangeSuggestion.confidence.desc())
        )).scalars().all()
        for g in rows[:limit]:
            detail = g.change_type
            if g.target_groups:
                detail += f" → {g.target_groups}"
            if g.suggested_config:
                detail += f" ({g.suggested_config})"
            items.append({
                "source": SOURCE_GROUP,
                "id": g.id,
                "change_type": g.change_type,
                "target": g.group_id,
                "title": g.group_id,
                "detail": detail,
                "reason": g.reason,
                "confidence": g.confidence,
                "origin": _origin(g.based_on),
                "status": g.status,
                "apply_mode": APPLY_MODE_TWO_STEP,
                "created_at": _iso(g.created_at),
                "reviewed_at": _iso(g.reviewed_at),
                "applied_at": _iso(g.applied_at),
            })

    if source in ("all", SOURCE_PRICE):
        rows = (await session.execute(
            select(PriceChangeSuggestion, Channel.name)
            .outerjoin(Channel, PriceChangeSuggestion.channel_id == Channel.id)
            .where(PriceChangeSuggestion.status == status)
            .order_by(PriceChangeSuggestion.created_at.desc())
        )).all()
        for p, ch_name in rows[:limit]:
            items.append({
                "source": SOURCE_PRICE,
                "id": p.id,
                "change_type": "price_update",
                "target": f"{ch_name or '?'} · {p.model}",
                "title": f"{ch_name or '?'} · {p.model}",
                "detail": _price_change_text(p, ch_name),
                "reason": p.note,
                "confidence": p.confidence,
                "origin": p.source or "crawler",
                "status": p.status,
                "apply_mode": APPLY_MODE_IMMEDIATE,
                "created_at": _iso(p.created_at),
                "reviewed_at": _iso(p.resolved_at),
                "applied_at": _iso(p.resolved_at),
            })

    items.sort(key=lambda x: (-(x.get("confidence") or 0.0),
                              x.get("created_at") or ""))
    return items[:limit]


async def approve_unified(session, source: str, suggestion_id: int,
                          reviewed_by: str = "dashboard") -> dict:
    """统一批准: model/group → status=approved (待 apply); price → 立即写价行

    Raises KeyError (不存在) / ValueError (非 pending / 未知 source)
    """
    if source == SOURCE_PRICE:
        from db import price_suggestions as ps
        row, applied = await ps.approve_suggestion(session, suggestion_id)
        if row is None:
            raise KeyError(f"price suggestion {suggestion_id} not found")
        await session.commit()
        return {
            "ok": True, "source": SOURCE_PRICE, "id": row.id,
            "status": row.status, "applied": applied,
            "channel_id": row.channel_id, "apply_mode": APPLY_MODE_IMMEDIATE,
        }
    if source not in (SOURCE_MODEL, SOURCE_GROUP):
        raise ValueError(f"unknown source: {source}")
    cls = ModelChangeSuggestion if source == SOURCE_MODEL else GroupChangeSuggestion
    s = await session.get(cls, suggestion_id)
    if s is None:
        raise KeyError(f"{source} suggestion {suggestion_id} not found")
    if s.status != "pending":
        raise ValueError(f"建议当前 status='{s.status}', 只能批准 pending")
    s.status = "approved"
    s.reviewed_at = datetime.now()
    s.reviewed_by = reviewed_by
    await session.commit()
    return {
        "ok": True, "source": source, "id": suggestion_id,
        "status": "approved", "apply_mode": APPLY_MODE_TWO_STEP,
    }


async def reject_unified(session, source: str, suggestion_id: int,
                         reviewed_by: str = "dashboard",
                         note: Optional[str] = None) -> dict:
    if source == SOURCE_PRICE:
        from db import price_suggestions as ps
        row = await ps.reject_suggestion(session, suggestion_id, note=note)
        if row is None:
            raise KeyError(f"price suggestion {suggestion_id} not found")
        await session.commit()
        return {"ok": True, "source": SOURCE_PRICE, "id": row.id,
                "status": row.status, "apply_mode": APPLY_MODE_IMMEDIATE}
    if source not in (SOURCE_MODEL, SOURCE_GROUP):
        raise ValueError(f"unknown source: {source}")
    cls = ModelChangeSuggestion if source == SOURCE_MODEL else GroupChangeSuggestion
    s = await session.get(cls, suggestion_id)
    if s is None:
        raise KeyError(f"{source} suggestion {suggestion_id} not found")
    s.status = "rejected"
    s.reviewed_at = datetime.now()
    s.reviewed_by = reviewed_by
    await session.commit()
    return {"ok": True, "source": source, "id": suggestion_id,
            "status": "rejected", "apply_mode": APPLY_MODE_TWO_STEP}
