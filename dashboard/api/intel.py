"""Dashboard 情报 / 采集源 / 优惠审查 / 周报端点 (C1 拆分自 dashboard/routes.py)"""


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
    REPORTS_DIR,
    _auto_join_min_confidence,
    _auto_join_non_t0,
    _list_weekly_reports,
    _safe_json_list,
)


router = APIRouter()


@router.get("/api/promotions")
async def get_promotions(
    status: str = "active",
    include_flagged: bool = False,
    session: AsyncSession = Depends(get_session),
):
    """优惠活动列表

    P2 fix (2026-08-20): 默认过滤 flagged=1 条目 (AI 解析不确定的垃圾数据),
    只展示可信的优惠情报。?include_flagged=true 查看全部 (调试用)。

    去重: 按 (provider, title) GROUP BY 取最新一条, 避免历史重复入库淹没列表。
    """
    # 子查询: 每个 (provider, title) 取最大 id (即最新插入的那条)
    subq = (
        select(
            Promotion.provider,
            Promotion.title,
            func.max(Promotion.id).label("max_id"),
        )
        .where(Promotion.status == status)
        .group_by(Promotion.provider, Promotion.title)
        .subquery()
    )
    stmt = select(Promotion).join(subq, Promotion.id == subq.c.max_id)
    if not include_flagged:
        stmt = stmt.where(Promotion.flagged == 0)
    stmt = stmt.order_by(Promotion.created_at.desc()).limit(50)
    result = await session.execute(stmt)
    promotions = result.scalars().all()

    return [
        {
            "id": p.id,
            "provider": p.provider,
            "title": p.title,
            "discount_desc": p.discount_desc,
            "end_date": p.end_date,
            "status": p.status,
            "confidence": p.confidence,
            "url": p.url,
            "created_at": p.created_at.isoformat() if p.created_at else None,
        }
        for p in promotions
    ]


@router.get("/api/sources")
async def list_sources(session: AsyncSession = Depends(get_session)):
    """V4.8.3: 列出所有采集源（合并内存定义 + DB 状态）

    返回每个源的: provider / source_type / url / poll_interval / status /
    last_check_at / error_count / consecutive_no_change / enabled / api_endpoint_configured

    用途: 采集源管理仪表盘展示 + 诊断
    """
    from intelligence.sources import get_all_sources
    from intelligence.sources.base import DEFAULT_POLL_INTERVALS

    mem_sources = get_all_sources()

    # 批量从 DB 读状态 (按 provider+url 索引)
    db_sources_map = {}
    db_result = await session.execute(select(crud.IntelSource))
    for row in db_result.scalars():
        db_sources_map[(row.provider, row.url)] = row

    sources_list = []
    for src in mem_sources:
        db_src = db_sources_map.get((src.provider, src.url))
        interval = src.poll_interval or DEFAULT_POLL_INTERVALS.get(src.source_type, 900)
        sources_list.append({
            "provider": src.provider,
            "source_type": src.source_type,
            "url": src.url or "(API only)",
            "poll_interval": interval,
            "status": db_src.status if db_src else "new",
            "last_check_at": db_src.last_check_at.isoformat() if db_src and db_src.last_check_at else None,
            "error_count": db_src.error_count if db_src else 0,
            "consecutive_no_change": db_src.consecutive_no_change if db_src else 0,
            "enabled": src.enabled and (not db_src or db_src.status != "disabled"),
            # 2026-11-04: 代码级停用 (enabled=False) — 与 DB toggle 是两套闸门,
            # 代码停用的源不可通过 toggle/手动采集唤醒, UI 需灰掉按钮并标注原因
            "code_disabled": not src.enabled,
            "api_endpoint_configured": bool(getattr(src, "api_endpoint", None)),
        })

    # 按 provider 分组排序
    sources_list.sort(key=lambda s: (s["provider"], s["source_type"]))

    return {"count": len(sources_list), "sources": sources_list}


@router.post("/api/sources/{provider}/toggle")
async def toggle_source(
    provider: str,
    session: AsyncSession = Depends(get_session),
):
    """V4.8.3: 启用/禁用某个 provider 的所有采集源

    在 DB 中把 status 切换为 disabled / active。
    scheduler._run_source_task 检查 DB status, disabled 时跳过。
    """
    from intelligence.sources import get_source_by_provider

    sources = get_source_by_provider(provider)
    if not sources:
        raise HTTPException(status_code=404, detail=f"Unknown provider: {provider}")
    # 2026-11-04: 代码级停用的源不能被 toggle 唤醒 (否则出现"显示启用但永不采集")
    if not any(s.enabled for s in sources):
        raise HTTPException(
            status_code=409,
            detail=(
                f"{provider} 的采集源已在代码中停用 (enabled=False), "
                "无法通过开关启用; 如需恢复请改 intelligence/sources 下的源定义"
            ),
        )
    new_status = None
    toggled = 0
    for src in sources:
        db_src = await crud.get_intel_source_by_provider_url(session, src.provider, src.url)
        if db_src:
            if db_src.status == "disabled":
                db_src.status = "active"
                new_status = "active"
            else:
                db_src.status = "disabled"
                new_status = "disabled"
            toggled += 1
        else:
            # DB 无行 → upsert 一条并设为 disabled
            await crud.upsert_intel_source(
                session,
                provider=src.provider,
                url=src.url,
                source_type=src.source_type,
                poll_interval=src.poll_interval or 900,
            )
            # 刚 upsert 是 active, 如果要 disable 需要再查一次
            db_src = await crud.get_intel_source_by_provider_url(session, src.provider, src.url)
            if db_src:
                db_src.status = "disabled"
                new_status = "disabled"
                toggled += 1

    await session.commit()
    return {"status": "ok", "provider": provider, "new_status": new_status, "toggled": toggled}


@router.post("/api/sources/{provider}/interval")
async def update_source_interval(
    provider: str,
    interval: int = Query(..., description="新的轮询间隔（秒）", ge=60, le=604800),
    session: AsyncSession = Depends(get_session),
):
    """V4.8.3: 调整某个 provider 所有源的 poll_interval

    写入 DB intel_sources.poll_interval。
    注意: 实际调度间隔在 scheduler.start_scheduler 时从内存 source 定义读取,
    此端点仅更新 DB 记录 (仪表盘展示用 + 下次重启时如读 DB 可生效)。
    要立即生效需重启服务。
    """
    from intelligence.sources import get_source_by_provider

    sources = get_source_by_provider(provider)
    if not sources:
        raise HTTPException(status_code=404, detail=f"Unknown provider: {provider}")

    updated = 0
    for src in sources:
        db_src = await crud.get_intel_source_by_provider_url(session, src.provider, src.url)
        if db_src:
            db_src.poll_interval = interval
            updated += 1
        else:
            await crud.upsert_intel_source(
                session,
                provider=src.provider,
                url=src.url,
                source_type=src.source_type,
                poll_interval=interval,
            )
            updated += 1

    await session.commit()
    return {"status": "ok", "provider": provider, "new_interval": interval, "updated": updated}


@router.post("/api/sources/run-now")
async def run_source_now(provider: str = Query(..., description="厂商标识，如 deepseek / qwen / glm")):
    """手动触发指定 provider 的情报采集（不等定时器）

    Phase 2A-4：改完代码想立刻验证、刚加完新 source 不想等 15 分钟时用。
    任务在后台跑（fire-and-forget），接口立即返回。

    Returns:
        200: { "status": "started", "provider": "...", "count": N }
        400: 未知 provider
    """
    from intelligence.scheduler import run_source_now as _run_now
    from intelligence.sources import get_source_by_provider

    count = await _run_now(provider)
    if count == 0:
        # 2026-11-04: 区分"未知 provider"与"已知但代码级停用" (后者不是 404 语义)
        known = get_source_by_provider(provider)
        if known:
            raise HTTPException(
                status_code=409,
                detail=f"{provider} 的采集源已代码级停用 (enabled=False), 无法手动采集",
            )
        raise HTTPException(status_code=400, detail=f"Unknown provider: {provider}")

    return {
        "status": "started",
        "provider": provider,
        "count": count,
        "note": "task 在后台跑，fire-and-forget",
    }


@router.get("/api/pending-review")
async def get_pending_review(
    limit: int = Query(50, ge=1, le=200),
    session: AsyncSession = Depends(get_session),
):
    """Phase 4 E1: 列出 AI 推断但尚未人工确认的能力变更。

    数据源: model_capabilities_log WHERE approved=0 AND source='ai_infer'
    按创建时间倒序。

    返回每条记录包含:
    - id, model_id, field_changed, old_value, new_value
    - confidence, created_at
    - display_name (来自 model_registry, 方便用户判断)
    - 待确认原因 (按 confidence 分级)
    """
    rows = await crud.list_pending_review(session, limit=limit)
    items = []
    for log, registry in rows:
        items.append({
            "id": log.id,
            "model_id": log.model_id,
            "display_name": registry.display_name if registry else None,
            "field_changed": log.field_changed,
            "old_value": log.old_value,
            "new_value": log.new_value,
            "confidence": log.confidence,
            "provider": log.provider,
            "created_at": log.created_at.isoformat() if log.created_at else None,
            "confidence_level": (
                "high" if (log.confidence or 0) >= 0.8
                else "medium" if (log.confidence or 0) >= 0.6
                else "low"
            ),
        })
    return {
        "count": len(items),
        "items": items,
    }


@router.post("/api/pending-review/{log_id}/approve")
async def approve_pending_review(
    log_id: int,
    session: AsyncSession = Depends(get_session),
):
    """人工批准一条能力变更 (Phase 4 E1)。

    行为:
    - log.approved 置 1
    - 若 field_changed == "tier": 同步更新 model_registry.tier + 从旧 tier 组踢出 + 加入新 tier 组
    - 其它字段 (capabilities / context_length / modality / metadata / create) 仅作记录
    - P1-1 fix: commit 后调 route_engine.refresh_cache() 让路由立即拿到新 tier/成员

    返回:
    - 200: { status: "approved", log_id, field_changed, applied, model_id, new_group }
    - 404: log 不存在
    """
    log = await crud.approve_capability_change(session, log_id)
    if not log:
        raise HTTPException(status_code=404, detail=f"Pending review {log_id} not found")
    await session.commit()

    # P1-1 fix: 路由缓存即刻刷新. 失败只 logger 警告, 不让 dashboard 5xx.
    # V4.8.5 fix: 补局部 import, 否则 NameError 被 except 吞掉, 缓存实际从不刷新
    try:
        from gateway.router import route_engine
        await route_engine.refresh_cache()
    except Exception as e:
        logger.warning("approve 后刷新路由缓存失败: log_id=%s err=%s", log_id, e)

    applied = log.field_changed == "tier" and log.new_value is not None
    # 若 tier 迁移, 报上新 group_id (供 dashboard UI 反馈)
    new_group = None
    if log.field_changed == "tier" and log.new_value:
        new_group = await crud.find_target_group_for_tier(session, log.new_value)
    # V4.8.6: create 批准时检查渠道可用性, 返回 channel_ok 给前端提示
    channel_activated = False
    if log.field_changed == "create":
        channel_activated = await crud.has_available_channel(session, log.model_id)
    return {
        "status": "approved",
        "log_id": log.id,
        "field_changed": log.field_changed,
        "applied": applied,
        "model_id": log.model_id,
        "new_group": new_group,
        "channel_activated": channel_activated,
    }


@router.post("/api/pending-review/{log_id}/reject")
async def reject_pending_review(
    log_id: int,
    session: AsyncSession = Depends(get_session),
):
    """人工拒绝一条能力变更 (Phase 4 E1)。

    行为:
    - log.approved 置 1 (拒绝 = 不再待确认)
    - 不动 model_registry (保留当前值)

    返回:
    - 200: { status: "rejected", log_id }
    - 404: log 不存在
    """
    log = await crud.reject_capability_change(session, log_id)
    if not log:
        raise HTTPException(status_code=404, detail=f"Pending review {log_id} not found")
    await session.commit()
    return {
        "status": "rejected",
        "log_id": log.id,
        "field_changed": log.field_changed,
    }


@router.get("/api/promotion-reviews")
async def list_promotion_reviews(
    limit: int = Query(50, ge=1, le=200),
    session: AsyncSession = Depends(get_session),
):
    """V4.8.4: 列出待审低置信度优惠

    数据源: promotion_review_queue WHERE approved=0
    按创建时间倒序。
    """
    rows = await crud.list_pending_promotion_reviews(session, limit=limit)
    items = []
    for r in rows:
        items.append({
            "id": r.id,
            "provider": r.provider,
            "title": r.title,
            "summary": r.summary,
            "url": r.url,
            "confidence": r.confidence,
            "confidence_level": (
                "high" if (r.confidence or 0) >= 0.8
                else "medium" if (r.confidence or 0) >= 0.6
                else "low"
            ),
            "created_at": r.created_at.isoformat() if r.created_at else None,
        })
    return {
        "count": len(items),
        "items": items,
    }


@router.post("/api/promotion-reviews/{review_id}/approve")
async def approve_promotion_review(
    review_id: int,
    session: AsyncSession = Depends(get_session),
):
    """V4.8.4: 批准低置信度优惠 → 从审查队列取出, 入 promotions 表

    流程:
    1. 从 raw_data 反序列化 ParseResult
    2. 调 _save_promotion 入 Promotion 表 (含去重 + sanity check)
    3. 审查记录标记 approved=1, action="approved"
    """
    review = await crud.get_promotion_review(session, review_id)
    if not review:
        raise HTTPException(status_code=404, detail=f"Review {review_id} not found")
    if review.approved == 1:
        raise HTTPException(status_code=400, detail="已处理")

    # 从 raw_data 反序列化 ParseResult
    from schemas.intel import ParseResult
    from intelligence.healer import _save_promotion
    from types import SimpleNamespace

    raw = json.loads(review.raw_data) if review.raw_data else {}
    # 去掉 _save_promotion 内部会添加的 _source_type / _intelligence_kind
    raw.pop("_source_type", None)
    raw.pop("_intelligence_kind", None)
    try:
        result = ParseResult(**raw)
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"raw_data 反序列化失败: {e}",
        )

    # 构造轻量 source 对象供 _save_promotion 使用
    fake_source = SimpleNamespace(
        provider=review.provider,
        source_type=raw.get("source_type", "web_page"),
        url=review.url or "",
    )

    # 入 Promotion 表 (内部含 7 天去重 + sanity check + model_sync)
    await _save_promotion(result, fake_source)

    # 标记审查记录
    review.approved = 1
    review.action = "approved"
    review.reviewed_at = datetime.now()
    await session.commit()

    logger.info(f"优惠审查批准入库: review_id={review_id} provider={review.provider}")
    return {
        "status": "approved",
        "review_id": review_id,
        "provider": review.provider,
    }


@router.post("/api/promotion-reviews/{review_id}/reject")
async def reject_promotion_review(
    review_id: int,
    session: AsyncSession = Depends(get_session),
):
    """V4.8.4: 拒绝低置信度优惠 → 不入 promotions 表, 保留审查记录

    审查记录标记 approved=1, action="rejected", 留底供后续审计。
    """
    review = await crud.get_promotion_review(session, review_id)
    if not review:
        raise HTTPException(status_code=404, detail=f"Review {review_id} not found")
    if review.approved == 1:
        raise HTTPException(status_code=400, detail="已处理")

    review.approved = 1
    review.action = "rejected"
    review.reviewed_at = datetime.now()
    await session.commit()

    logger.info(f"优惠审查拒绝: review_id={review_id} provider={review.provider}")
    return {
        "status": "rejected",
        "review_id": review_id,
    }


@router.post("/api/cross-source/discrepancies/{discrepancy_id}/resolve")
async def resolve_cross_source_discrepancy(
    discrepancy_id: int,
    payload: dict,
    session: AsyncSession = Depends(get_session),
):
    """Phase 4 E3: 人工拍板跨源分歧。

    body: {
        "resolved_value": "<最终值>" 或 JSON 字符串 for capabilities,
        "resolved_note": "可选备注",
        "ignored": false  # true 时状态为 ignored
    }

    P1-10 fix: 拍板后调 route_engine.refresh_cache() 并回流 model_registry:
    - tier / capabilities / context_length / modality 字段拍板后, 将结果写一条
      model_capabilities_log (source="human_resolve", confidence=1.0, approved=1)
      并同步更新 model_registry 对应字段. 下一个请求路由能拿到新值.
    - ignored=true 时不写 registry (表示误报, 只改 discrepancy 状态).
    - 其它字段 (e.g. benchmark_scores) 仅动 discrepancy, 不写 registry.
    """
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="payload must be dict")
    resolved_value = payload.get("resolved_value")
    resolved_note = payload.get("resolved_note")
    ignored = bool(payload.get("ignored", False))
    # P1-12 fix: ignored=true 时允许 resolved_value 为空 (仅作误报标记, 不需拍板值).
    # 非 ignored 才校验 resolved_value 必填, 避免上游调用方误传空值被 400 拒掉.
    if not ignored and resolved_value is None:
        raise HTTPException(status_code=400, detail="resolved_value required")

    row = await crud.resolve_cross_source_discrepancy(
        session,
        discrepancy_id=discrepancy_id,
        resolved_value=resolved_value,
        resolved_note=resolved_note,
        ignored=ignored,
    )
    if not row:
        raise HTTPException(status_code=404, detail=f"Discrepancy {discrepancy_id} not found")

    # P1-10 fix: 人工拍板后, 同步更新 model_registry 字段 (tier/capabilities/context_length/modality)
    applied = False
    if not ignored and row.field_changed in ("tier", "capabilities", "context_length", "modality"):
        # V6.23c: capabilities 写值校验 — 人工输入裸数组 [reasoning,...] 会再造
        # 前端渲染爆的坏值 (2026-12-05 glm-5.4 实证)。要求合法 JSON 数组, 否则 400。
        if row.field_changed == "capabilities":
            caps_list = _safe_json_list(resolved_value)
            if caps_list is None:
                raise HTTPException(
                    status_code=400,
                    detail=f"capabilities 必须是 JSON 数组 (如 [\"reasoning\",\"code\"]), "
                           f"收到: {resolved_value!r}",
                )
            resolved_value = json.dumps(caps_list, ensure_ascii=False)
        from db.models import ModelRegistry

        registry = await session.get(ModelRegistry, row.model_id)
        if registry:
            old_value = getattr(registry, row.field_changed, None)
            # P1-7 fix: 先捕获旧值, 再 mutate, 最后 logger
            registry_updates = {
                "tier": resolved_value,
                "capabilities": resolved_value,
                "context_length": int(resolved_value) if row.field_changed == "context_length" else None,
                "modality": resolved_value,
            }
            new_field_value = registry_updates[row.field_changed]
            if row.field_changed == "context_length" and new_field_value is None:
                logger.warning(
                    "resolve context_length 解析失败: model=%s_value=%s",
                    row.model_id, resolved_value,
                )
            else:
                setattr(registry, row.field_changed, new_field_value)
                # 同步写一条 audit log (source="human_resolve", approved=1, 永久生效)
                await crud.log_capability_change(
                    session,
                    model_id=row.model_id,
                    field_changed=row.field_changed,
                    old_value=str(old_value) if old_value is not None else None,
                    new_value=str(new_field_value),
                    source="human_resolve",
                    confidence=1.0,
                    approved=1,
                )
                logger.info(
                    "resolve 同源: model=%s %s %s -> %s (discrepancy_id=%d)",
                    row.model_id, row.field_changed, old_value, new_field_value, discrepancy_id,
                )
                applied = True
        else:
            logger.warning(
                "resolve 时 registry 缺失: model=%s (discrepancy_id=%d)",
                row.model_id, discrepancy_id,
            )

    await session.commit()

    # P1-10 fix: 路由缓存即刻刷新. 失败只 logger 警告, 不让 dashboard 5xx.
    # V4.8.5 fix: 补局部 import, 否则 NameError 被 except 吞掉, 缓存实际从不刷新
    try:
        from gateway.router import route_engine
        await route_engine.refresh_cache()
    except Exception as e:
        logger.warning("resolve 后刷新路由缓存失败: discrepancy_id=%s err=%s", discrepancy_id, e)

    return {
        "status": "ignored" if ignored else "resolved",
        "discrepancy_id": row.id,
        "model_id": row.model_id,
        "field_changed": row.field_changed,
        "resolved_value": row.resolved_value,
        "applied": applied,
    }


@router.post("/api/cross-source/run-detection")
async def run_cross_source_detection():
    """手动触发跨源分歧检测 (Phase 4 E3)。

    Returns: { total_models, with_discrepancy, recorded }
    """
    from intelligence.cross_source_validator import detect_and_record
    try:
        summary = await detect_and_record()
    except Exception as e:
        logger.error(f"跨源检测失败: {e}")
        raise HTTPException(status_code=500, detail=f"Detection failed: {e}")
    return summary


@router.get("/api/reports")
async def list_reports():
    """列出 reports/ 下所有周报 + 指向 latest 的元信息。

    Returns:
        {
            "count": int,
            "latest": {date, filename, mtime, size_bytes} | None,
            "reports": [{date, filename, size_bytes, modified_at}, ...]
        }

    Note: 目录不存在 (未跑过 generate_weekly_report) 时返 count=0, latest=null。
    """
    reports = _list_weekly_reports()
    latest_path = REPORTS_DIR / "weekly-latest.md"
    latest: dict | None = None
    if latest_path.exists():
        stat = latest_path.stat()
        latest = {
            "filename": "weekly-latest.md",
            "size_bytes": stat.st_size,
            "modified_at": stat.st_mtime,
            # latest 的 period_start 从第一个 weekly_*.md 推断
            "date": reports[0]["date"] if reports else None,
        }
    return {
        "count": len(reports),
        "latest": latest,
        "reports": reports,
    }


@router.get("/api/reports/latest")
async def get_latest_report():
    """返回 weekly-latest.md 原文 (Markdown)。)

    用于 Dashboard 渲染。报头 X-AIMC-Meta 携带元数据 (date / size / modified_at)。
    """
    latest_path = REPORTS_DIR / "weekly-latest.md"
    if not latest_path.exists():
        raise HTTPException(
            status_code=404,
            detail="weekly-latest.md 不存在 — 请先跑 python scripts/generate_weekly_report.py",
        )
    text = latest_path.read_text(encoding="utf-8")
    stat = latest_path.stat()
    # V6.5 (production-review S6): 周报原文含采集来的第三方数据 (模型名/URL 等),
    # 直接拼 HTML = 管理域存储型 XSS。escape 后前端 DOMParser 的 textContent
    # 会自动反转义回原文, marked 渲染链路零改动。
    return HTMLResponse(
        content=f"<pre class='report-md'>{html.escape(text)}</pre>",
        headers={
            "X-AIMC-Size": str(stat.st_size),
            "X-AIMC-Modified": str(int(stat.st_mtime)),
            "Cache-Control": "no-cache",
        },
    )


@router.get("/api/reports/{date}")
async def get_report_by_date(date: str):
    """返回指定日期的周报 Markdown。date 格式 YYYY-MM-DD。"""
    # 防路径穿越 — 只允许 YYYY-MM-DD 格式
    import re as _re
    if not _re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        raise HTTPException(status_code=400, detail=f"Invalid date format: {date}")
    report_path = REPORTS_DIR / f"weekly_{date}.md"
    if not report_path.exists():
        raise HTTPException(
            status_code=404,
            detail=f"周报 weekly_{date}.md 不存在",
        )
    text = report_path.read_text(encoding="utf-8")
    # V6.5 (production-review S6): 同 get_latest_report — 先 escape 防存储型 XSS
    return HTMLResponse(
        content=f"<pre class='report-md'>{html.escape(text)}</pre>",
        headers={"Cache-Control": "no-cache"},
    )


@router.get("/api/ops/auto-join-metrics")
async def get_auto_join_metrics(
    days: int = Query(14, ge=1, le=90),
    session: AsyncSession = Depends(get_session),
):
    """V6.3 F3: 自动入组数据积累埋点 (纯只读, 不写任何数据)。

    5 组指标, 服务 AUTO_JOIN_NON_T0 开启决策 (S1-S4):
    - pending_review 积压: model_capabilities_log approved=0 的当前堆积 + 近 N 天每周新增
    - tier 分布: ai_infer 推断结果里 T0-T4 各档占比
    - 审批负担: 近 N 天人工处理量 (2026-09-09 起三态可拆分: 1=批准 / -1=拒绝;
      此前历史行均为 1, 无法回溯拆分, 计入批准数)
    - 组路由命中: usage_logs 按 group_id 计数, tier:xxx = 组路由请求占比, NULL = 精确路由
    - infer_tier 盲区: metadata log 行 new_value JSON 里 inferred_tier=null 的占比
      (parser.py infer_tier 对无法从模型名推断参数规模的返回 None, 这些模型永远
      无法自动入组, 是 AUTO_JOIN 决策的关键盲区)
    """
    # V6.4.1 时区统一: 全库 DATETIME 列已统一 Python 本地时间,
    # 本端点两张表同一语义, 单一 cutoff (此前 capabilities_log=UTC /
    # usage_logs=本地 双轨, 需 cutoff_utc/cutoff_local 两个窗口)。
    now = datetime.now()
    cutoff = now - timedelta(days=days)

    # --- 1) pending_review 积压 (当前 + 每周新增) ---
    pending_total = (
        await session.execute(
            select(func.count(ModelCapabilitiesLog.id))
            .where(ModelCapabilitiesLog.approved == 0)
            .where(ModelCapabilitiesLog.source == "ai_infer")
        )
    ).scalar() or 0

    week_buckets = {
        "0-7d": (now - timedelta(days=7), now),
        "7-14d": (now - timedelta(days=14), now - timedelta(days=7)),
        "14d+": (datetime(2000, 1, 1), now - timedelta(days=14)),
    }
    pending_weekly = []
    if days >= 7:
        for label, (start, end) in week_buckets.items():
            if label == "7-14d" and days < 14:
                continue
            cnt = (
                await session.execute(
                    select(func.count(ModelCapabilitiesLog.id))
                    .where(ModelCapabilitiesLog.approved == 0)
                    .where(ModelCapabilitiesLog.source == "ai_infer")
                    .where(ModelCapabilitiesLog.created_at >= start)
                    .where(ModelCapabilitiesLog.created_at < end)
                )
            ).scalar() or 0
            pending_weekly.append({"bucket": label, "count": cnt})

    # --- 2) tier 分布 (ai_infer 行, new_value 是 'T0'-'T4' 的 tier 行) ---
    tier_rows = (
        await session.execute(
            select(ModelCapabilitiesLog.new_value, func.count(ModelCapabilitiesLog.id))
            .where(ModelCapabilitiesLog.source == "ai_infer")
            .where(ModelCapabilitiesLog.field_changed == "tier")
            .group_by(ModelCapabilitiesLog.new_value)
        )
    ).all()
    tier_distribution = {row[0] or "(null)": row[1] for row in tier_rows}

    # --- 3) 审批负担 (处理量; 2026-09-09 起三态可拆分: 1=批准 / -1=拒绝) ---
    reviewed_count = (
        await session.execute(
            select(func.count(ModelCapabilitiesLog.id))
            .where(ModelCapabilitiesLog.source == "ai_infer")
            .where(ModelCapabilitiesLog.approved != 0)
            .where(ModelCapabilitiesLog.created_at >= cutoff)
        )
    ).scalar() or 0
    approved_count = (
        await session.execute(
            select(func.count(ModelCapabilitiesLog.id))
            .where(ModelCapabilitiesLog.source == "ai_infer")
            .where(ModelCapabilitiesLog.approved == 1)
            .where(ModelCapabilitiesLog.created_at >= cutoff)
        )
    ).scalar() or 0
    rejected_count = max(reviewed_count - approved_count, 0)

    # --- 4) 组路由命中 (usage_logs 按 group_id) ---
    group_rows = (
        await session.execute(
            select(UsageLog.group_id, func.count(UsageLog.id))
            .where(UsageLog.created_at >= cutoff)
            .group_by(UsageLog.group_id)
        )
    ).all()
    total_requests = sum(row[1] for row in group_rows)
    group_routing_items = []
    grouped_requests = 0
    for group_id, cnt in sorted(group_rows, key=lambda r: -r[1]):
        label = group_id or "(精确路由)"
        if group_id and group_id.startswith("tier:"):
            grouped_requests += cnt
        pct = (cnt / total_requests * 100) if total_requests else 0.0
        group_routing_items.append({"group_id": label, "count": cnt, "pct": round(pct, 1)})

    # rag_demo embedding/rerank 流量单列 (2026-09-09 起 rag_demo 直连 aimc):
    # usage_logs.model 存上游 raw 名, 非 LLM 计量面, 单列避免混入 LLM 调量曲线
    rag_bge_names = ["BAAI/bge-m3", "BAAI/bge-reranker-v2-m3"]
    rag_bge_count = (
        await session.execute(
            select(func.count(UsageLog.id))
            .where(UsageLog.created_at >= cutoff)
            .where(UsageLog.model.in_(rag_bge_names))
        )
    ).scalar() or 0

    # --- 5) infer_tier 盲区 (metadata 行 new_value JSON inferred_tier=null) ---
    meta_rows = (
        await session.execute(
            select(ModelCapabilitiesLog.new_value)
            .where(ModelCapabilitiesLog.source == "ai_infer")
            .where(ModelCapabilitiesLog.field_changed == "metadata")
        )
    ).scalars().all()
    meta_total = 0
    meta_tier_null = 0
    for nv in meta_rows:
        try:
            obj = json.loads(nv) if nv else {}
        except (ValueError, TypeError):
            continue
        if not isinstance(obj, dict):
            continue
        meta_total += 1
        if obj.get("inferred_tier") is None:
            meta_tier_null += 1

    return {
        "days": days,
        # V6.4 S3 (2026-09-11): AUTO_JOIN_NON_T0=True 已生效 + confidence 门槛, 只读快照
        "auto_join_enabled": _auto_join_non_t0(),
        "auto_join_min_confidence": _auto_join_min_confidence(),
        "pending_review": {
            "total": pending_total,
            "weekly": pending_weekly,
        },
        "tier_distribution": tier_distribution,
        "review_burden": {
            "reviewed_count": reviewed_count,
            "approved_count": approved_count,
            "rejected_count": rejected_count,
            "note": "批准/拒绝自 2026-09-09 起可区分 (approved: 1=批准/-1=拒绝); "
                    "此前处理的行均存为 1, 计入批准数",
        },
        "group_routing": {
            "total_requests": total_requests,
            "grouped_requests": grouped_requests,
            "grouped_pct": round(grouped_requests / total_requests * 100, 1) if total_requests else 0.0,
            "items": group_routing_items,
        },
        "rag_embedding_rerank": {
            "count": rag_bge_count,
            "pct": round(rag_bge_count / total_requests * 100, 1) if total_requests else 0.0,
            "note": "rag_demo 的 /v1/embeddings、/v1/rerank 流量 (2026-09-09 起直连 aimc), "
                    "按上游 raw 名 BAAI/bge-m3、BAAI/bge-reranker-v2-m3 统计; "
                    "非 LLM 计量面, 对比 LLM 调量曲线时请扣除",
        },
        "tier_blind_spot": {
            "metadata_total": meta_total,
            "tier_null": meta_tier_null,
            "pct": round(meta_tier_null / meta_total * 100, 1) if meta_total else 0.0,
        },
    }
