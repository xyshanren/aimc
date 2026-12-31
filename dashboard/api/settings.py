"""Dashboard 设置 / 缓存刷新 / 任务健康端点 (C1 拆分自 dashboard/routes.py)"""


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
    ALLOWED_RUNTIME_KEYS,
)


router = APIRouter()


@router.get("/api/settings/alert")
async def get_alert_settings(session: AsyncSession = Depends(get_session)):
    """API-Sec-2: 读当前告警 runtime override + .env 默认值

    返回每个 key 的: current (生效值) / override (DB 存的) / env_default (.env 兜底)
    - current 跟 override 一样 -> DB 有 override
    - current 跟 env_default 一样 -> DB 没 override, 用 .env
    """
    from config import settings
    env_defaults = {
        "alert_channel": settings.alert_channel,
        "bark_key": settings.bark_key,
        "bark_server": settings.bark_server,
        "serverchan_key": settings.serverchan_key,
        "feishu_webhook_url": settings.feishu_webhook_url,
    }
    overrides = {r.key: r.value for r in await crud.list_runtime_settings(session)}
    result = {}
    for key in sorted(ALLOWED_RUNTIME_KEYS):
        env_val = env_defaults.get(key, "")
        override_val = overrides.get(key)
        # 简化: key/webhook url 不暴露明文到 GET (避免 log 抓取), 只显示是否 override
        is_secret = key.endswith("_key") or key.endswith("_url")
        if is_secret:
            current_display = "(已配置)" if (override_val or env_val) else "(未配置)"
            override_display = "(已设置)" if override_val else None
            env_display = "(已设置)" if env_val else "(未配置)"
        else:
            current_display = override_val or env_val
            override_display = override_val
            env_display = env_val
        result[key] = {
            "current": current_display,
            "override": override_display,
            "env_default": env_display,
            "is_override": override_val is not None,
        }
    return result


@router.get("/api/settings/router-score-weights")
async def get_router_score_weights(session: AsyncSession = Depends(get_session)):
    """P0-7 (2026-08-14): 读 router score weights

    返回当前生效的 5 维权重:
    - weights: 当前值 (从 settings_runtime 读, 缺则用 router __init__ 默认值)
    - defaults: router __init__ 写死的兜底值
    - sum: 5 个权重之和 (应该接近 1.0)
    """
    import json as _json
    from db.models import SettingsRuntime
    from gateway.router import route_engine

    defaults = {
        "W_PRICE": 0.40, "W_QUOTA": 0.30, "W_SUCCESS": 0.20,
        "W_RECENCY": 0.05, "W_PRIORITY": 0.05,
    }
    row = (await session.execute(
        select(SettingsRuntime).where(SettingsRuntime.key == "router_score_weights")
    )).scalars().first()
    override = None
    if row is not None and row.value is not None:
        try:
            override = _json.loads(row.value)
        except Exception:
            pass
    weights = override if override is not None else route_engine._score_weights
    return {
        "weights": weights,
        "defaults": defaults,
        "override": override,
        "sum": round(sum(weights.values()), 4),
        "description": {
            "W_PRICE": "价格分数权重 (越便宜分越高, 0-1)",
            "W_QUOTA": "配额分数权重 (剩余越多分越高)",
            "W_SUCCESS": "成功率分数权重 (cooldown 跳过, 1h 内 0.5, 1h 外 1.0)",
            "W_RECENCY": "最近路由时间权重 (越久没用越优先)",
            "W_PRIORITY": "渠道优先级权重 (priority/100)",
        },
    }


@router.put("/api/settings/router-score-weights")
async def set_router_score_weights(
    payload: dict,
    session: AsyncSession = Depends(get_session),
):
    """P0-7 (2026-08-14): 改 router score weights

    Body:
    {
        "weights": {
            "W_PRICE": 0.5,    # 价格优先 (省钱)
            "W_QUOTA": 0.2,
            "W_SUCCESS": 0.2,
            "W_RECENCY": 0.05,
            "W_PRIORITY": 0.05
        }
    }

    校验:
    - 必须含 5 个 W_* 字段
    - 每个值在 [0, 1] 范围
    - sum 应接近 1.0 (但不强求)

    写 db 后, router cache 60s 内自动 refresh (P0-4 TTL).
    想立即生效: POST /api/cache/refresh
    """
    import json as _json
    if not isinstance(payload, dict) or "weights" not in payload:
        raise HTTPException(status_code=400, detail="body must be {weights: {...}}")
    weights = payload["weights"]
    if not isinstance(weights, dict):
        raise HTTPException(status_code=400, detail="weights must be dict")

    required = {"W_PRICE", "W_QUOTA", "W_SUCCESS", "W_RECENCY", "W_PRIORITY"}
    missing = required - set(weights.keys())
    extra = set(weights.keys()) - required
    if missing or extra:
        raise HTTPException(
            status_code=400,
            detail=f"weights must have exactly {sorted(required)}, missing={sorted(missing)}, extra={sorted(extra)}",
        )
    for k, v in weights.items():
        if not isinstance(v, (int, float)) or v < 0 or v > 1:
            raise HTTPException(status_code=400, detail=f"{k}={v} must be number in [0, 1]")

    value = _json.dumps(weights, ensure_ascii=False)
    await crud.set_runtime_setting(session, "router_score_weights", value)
    await session.commit()
    return {"ok": True, "weights": weights, "note": "router cache 60s 内 refresh"}


@router.put("/api/settings/alert")
async def set_alert_settings(
    payload: dict,
    session: AsyncSession = Depends(get_session),
):
    """API-Sec-2: 改告警 runtime override, 立即生效 (不重启)

    body 格式:
    {
        "alert_channel": "feishu",            // 设为 feishu
        "bark_key": null,                     // 删 override (回退 .env)
        "feishu_webhook_url": "https://..."   // 设为新值
    }

    只接受白名单字段; value=null 表示删 override.
    """
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="payload must be dict")

    # 白名单校验
    invalid = set(payload.keys()) - ALLOWED_RUNTIME_KEYS
    if invalid:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid keys: {sorted(invalid)}. Allowed: {sorted(ALLOWED_RUNTIME_KEYS)}",
        )

    updated = []
    cleared = []
    for key, value in payload.items():
        if value is None:
            await crud.set_runtime_setting(session, key, None)
            cleared.append(key)
        else:
            if not isinstance(value, str):
                raise HTTPException(
                    status_code=400,
                    detail=f"{key} must be string or null, got {type(value).__name__}",
                )
            await crud.set_runtime_setting(session, key, value)
            updated.append(key)

    # 立即刷 alerter cache (不依赖 POST /api/cache/refresh)
    from intelligence.alerter import refresh_settings_cache
    await refresh_settings_cache()

    logger.info(f"API-Sec-2: 更新 runtime settings: +{updated} -{cleared}")
    return {
        "status": "ok",
        "updated": updated,
        "cleared": cleared,
        "note": "立即生效, 不需要重启 uvicorn",
    }


@router.post("/api/cache/refresh")
async def refresh_route_cache():
    """手动刷新路由缓存 (Phase 3 #5)

    用途: 改完 channel / account / price 后立即生效, 不必等 5 分钟自动刷新.
    场景:
    - 改了 .env 的 key 重新跑 manual_import.py
    - 跑了 refresh_siliconflow_models.py 加了新 model
    - 在 DB 里手动改了 priority
    - API-Sec-2: 手动刷 alerter settings cache (虽然 PUT /api/settings/alert 已自动刷)

    Returns:
        200: { "status": "ok", "channels": N, "models": M }
    """
    from gateway.router import route_engine
    from intelligence.alerter import refresh_settings_cache

    try:
        await route_engine.refresh_cache()
    except Exception as e:
        logger.error(f"路由缓存刷新失败: {e}")
        raise HTTPException(status_code=500, detail=f"Refresh route failed: {e}")

    try:
        await refresh_settings_cache()
    except Exception as e:
        logger.error(f"告警 settings 缓存刷新失败: {e}")
        # 不抛 500, alerter cache 不是关键路径
        # (alerter 自己 fallback .env)

    channels = len(route_engine._channels_cache)
    models = len(route_engine.get_available_models())
    return {
        "status": "ok",
        "channels": channels,
        "models": models,
    }


@router.get("/api/jobs/health")
async def api_jobs_health(session: AsyncSession = Depends(get_session)):
    """调度任务健康卡 — job_health 全量一屏 (2026-11-04 合并"数据新鲜度"卡)

    数据源 job_health 表 (listener 逐次写入)。last_error_* 独立保留
    ("最近一次失败" 不被成功抹掉), last_duration_ms 为真实耗时近似
    (启动对账会把 >1h 的历史 epoch 垃圾清 NULL)。

    2026-11-04 晚: 原独立的"数据新鲜度"卡与本卡读同一张表 (前者=数据面
    last_success 分级, 后者=执行面 last_run/失败现场), 属同表双视图冗余 →
    合并进本端点: 增补 health 分级 (healthy/warning/stale/unknown) 与
    last_success_ago, 前端一次请求渲染 摘要环图 + 全量任务表。
    /api/data-freshness 端点保留向后兼容 (docs/dev/api.md 有档), 卡片已撤。

    排序: 最近执行优先; 失败中的 job 由前端标红。
    """
    from datetime import datetime as _dt

    from db.models import JobHealth

    result = await session.execute(
        select(JobHealth).order_by(JobHealth.last_run_at.desc())
    )
    rows = result.scalars().all()

    now = _dt.now()

    def _ago(dt) -> Optional[str]:
        if dt is None:
            return None
        delta = (now - dt).total_seconds()
        if delta < 60:
            return f"{int(delta)}秒前"
        if delta < 3600:
            return f"{int(delta // 60)}分钟前"
        if delta < 86400:
            return f"{int(delta // 3600)}小时前"
        return f"{int(delta // 86400)}天前"

    # V6.x (2027-01-01): 周期感知健康判定抽到 db/job_health_ops.py (ops 总览复用同口径)
    from db.job_health_ops import classify_health, interval_for_job

    def _interval_for(job_id: str) -> Optional[float]:
        return interval_for_job(job_id)

    def _health(r) -> str:
        return classify_health(r.job_id, r.last_success_at, now)

    return {
        "total": len(rows),
        "jobs": [{
            "job_id": r.job_id,
            "last_run_at": r.last_run_at.isoformat() if r.last_run_at else None,
            "last_success_at": (r.last_success_at.isoformat()
                                if r.last_success_at else None),
            "last_success_ago": _ago(r.last_success_at),
            "last_error_at": (r.last_error_at.isoformat()
                              if r.last_error_at else None),
            "last_error_msg": r.last_error_msg,
            "last_duration_ms": r.last_duration_ms,
            "total_runs": r.total_runs or 0,
            "total_successes": r.total_successes or 0,
            "total_failures": r.total_failures or 0,
            "health": _health(r),
        } for r in rows],
    }
