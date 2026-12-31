"""Dashboard 评测端点 (C1 拆分自 dashboard/routes.py)"""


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


_USAGE_FEEDBACK_RUNNING = False


_AGENT_RUNNING: set[str] = set()


@router.get("/api/eval/usage-suggestions")
async def eval_usage_suggestions(
    status: Optional[str] = Query(None, description="pending / approved / rejected / applied"),
    limit: int = Query(50, ge=1, le=200),
):
    """P3 用量回流产生的组/tier 调整建议 (based_on.source=usage_feedback).

    与方案A (model_cards 分数驱动) 共用 model_change_suggestions 表:
    这里是"纯用量证据"那一路, 审批/应用走既有的 /api/suggestions 流程。
    """
    from evaluation.usage_feedback import SOURCE_TAG
    stmt = (select(ModelChangeSuggestion)
            .where(ModelChangeSuggestion.based_on.like(f"%{SOURCE_TAG}%"))
            .order_by(ModelChangeSuggestion.id.desc()).limit(limit))
    if status:
        stmt = stmt.where(ModelChangeSuggestion.status == status)
    async with async_session_factory() as session:
        rows = list((await session.execute(stmt)).scalars().all())
    return {"count": len(rows), "items": [{
        "id": r.id,
        "model_id": r.model_id,
        "change_type": r.change_type,
        "suggested_value": r.suggested_value,
        "current_value": r.current_value,
        "reason": r.reason,
        "confidence": r.confidence,
        "status": r.status,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    } for r in rows]}


@router.post("/api/eval/usage-suggestions/run")
async def eval_usage_suggestions_run():
    """手动触发一轮 P3 用量回流建议 (fire-and-forget; 每周一 09:10 另有定时任务)."""
    asyncio.create_task(_run_usage_feedback_task())
    return {"status": "started"}


async def _run_usage_feedback_task() -> None:
    """后台跑一轮 P3 用量回流建议 (只写 pending 建议, 人工审批后才生效)."""
    global _USAGE_FEEDBACK_RUNNING
    from evaluation.usage_feedback import generate_suggestions
    _USAGE_FEEDBACK_RUNNING = True
    try:
        hits = await generate_suggestions(apply=True)
        logger.info("评测P3: 生成用量回流建议 %s 条", len(hits))
    except Exception:
        logger.exception("评测P3: 用量回流建议任务失败")
    finally:
        _USAGE_FEEDBACK_RUNNING = False


async def _run_agent_eval_task(model: str) -> None:
    from evaluation.agent_runner import run_agent_eval
    try:
        await run_agent_eval(model)
    except Exception:
        logger.exception("agent 评测任务失败: model=%s", model)
    finally:
        _AGENT_RUNNING.discard(model)


@router.get("/api/eval/agent-models")
async def eval_agent_models():
    """可跑 agent 评测的候选: T0/T1 + 订阅/免费渠道 (成本闸门)."""
    from evaluation.agent_runner import agent_eligible_models
    items = await agent_eligible_models()
    return {"count": len(items), "items": items}


@router.get("/api/eval/running")
async def eval_running():
    """评测页后台任务运行态 (2026-12-18): 前端据此决定是否 5s 跟进度.

    - agent: 正在跑 agent 边界评测的模型列表 (run_agent_eval 在跑)
    - usage: P3 用量回流建议生成是否在跑
    两者都是 fire-and-forget 后台任务, 跑完前端的跟进轮询自动停。
    """
    return {"agent": sorted(_AGENT_RUNNING), "usage": bool(_USAGE_FEEDBACK_RUNNING)}


@router.get("/api/eval/agent-runs")
async def eval_agent_runs(limit: int = Query(50, ge=1, le=200)):
    """最近 agent 评测 (按模型聚合)."""
    from evaluation.agent_runner import latest_agent_runs
    return {"count": 0, "items": await latest_agent_runs(limit=limit)}


@router.post("/api/eval/agent-run")
async def eval_agent_run_start(body: dict):
    """触发一轮 agent 评测 (fire-and-forget). 校验候选资格 (T0/T1 + 订阅/免费渠道)."""
    from evaluation.agent_runner import agent_eligible_models
    model = str(body.get("model") or "").strip()
    if not model:
        raise HTTPException(status_code=422, detail="缺少 model 字段")
    eligible = {d["model"] for d in await agent_eligible_models()}
    if model not in eligible:
        raise HTTPException(
            status_code=403,
            detail=f"模型 {model!r} 不在 agent 评测范围 (需 T0/T1 且有订阅/免费渠道; 成本闸门)")
    if model in _AGENT_RUNNING:
        raise HTTPException(status_code=409, detail=f"模型 {model!r} agent 评测进行中")
    _AGENT_RUNNING.add(model)
    asyncio.create_task(_run_agent_eval_task(model))
    return {"status": "started", "model": model}


@router.post("/api/eval/agent-suggest")
async def eval_agent_suggest():
    """agent 评测结果 → 建议中心 (pending, source=agent_eval).

    规则 (evaluation/agent_runner): 通过率 <45% 且 ∈{T0,T1} → 降档建议;
    通过率 ≥70% 且不在档位对应组 → 入组建议。建议中心人工审批后
    scripts/apply_suggestions.py 生效 (tier_change / add_to_group 都支持)。
    """
    async def _task():
        from evaluation.agent_runner import generate_agent_suggestions
        try:
            n = await generate_agent_suggestions(apply=True)
            logger.info("agent 评测建议: 写入 %s 条 pending", n)
        except Exception:
            logger.exception("agent 评测建议生成失败")

    asyncio.create_task(_task())
    return {"status": "started"}
