"""Dashboard 用量 / 成本 / 请求日志端点 (C1 拆分自 dashboard/routes.py)"""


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
    _TRANSCRIPT_CLIP,
    _build_cache_price_maps,
    _cache_saved_yuan,
    _cost_audit_row_dict,
    _cost_audit_totals,
    _nearest_rank_percentile,
    _resolve_key_label_map,
)


router = APIRouter()


@router.get("/api/usage/summary")
async def get_usage_summary(days: int = 7, session: AsyncSession = Depends(get_session)):
    """用量统计摘要 (滚动窗口按时间桶聚合, 缺桶补零)

    口径统一 (2026-09-13): 与全站一致用滚动窗口 cutoff=本地 now-days, 取代旧的
    "最近 N 个有数据的自然日" LIMIT 语义 (无 cutoff 扫全表 + 零流量日凭空消失)。
    days=1 按小时分桶 (近 24 小时分时, 消灭跨日半截桶), 其余按日分桶;
    桶轴在 Python 侧生成, 无数据时段补零行 — 图表不断轴。时间升序 (画图用)。
    """
    cutoff = datetime.now() - timedelta(days=days)
    hourly = days == 1
    bucket = (
        func.strftime("%Y-%m-%d %H:00", UsageLog.created_at)
        if hourly else func.date(UsageLog.created_at)
    )
    rows = {
        r.date: r
        for r in (
            await session.execute(
                select(
                    bucket.label("date"),
                    func.count(UsageLog.id).label("request_count"),
                    func.sum(UsageLog.input_tokens).label("total_input_tokens"),
                    func.sum(UsageLog.output_tokens).label("total_output_tokens"),
                    func.sum(UsageLog.reasoning_tokens).label("total_reasoning_tokens"),
                    func.avg(UsageLog.latency_ms).label("avg_latency_ms"),
                )
                .where(UsageLog.created_at >= cutoff)
                .group_by(bucket)
            )
        ).all()
    }

    # 完整桶轴: 滚动窗口覆盖到的时段全部产出, 含两端截段桶
    now = datetime.now()
    buckets = []
    if hourly:
        slot = cutoff.replace(minute=0, second=0, microsecond=0)
        while slot <= now:
            buckets.append(slot.strftime("%Y-%m-%d %H:00"))
            slot += timedelta(hours=1)
    else:
        day, today = cutoff.date(), now.date()
        while day <= today:
            buckets.append(day.isoformat())
            day += timedelta(days=1)

    return [
        {
            "date": b,
            "request_count": rows[b].request_count if b in rows else 0,
            "total_input_tokens": (rows[b].total_input_tokens or 0) if b in rows else 0,
            "total_output_tokens": (rows[b].total_output_tokens or 0) if b in rows else 0,
            # V6.x: 思考 token (关思考评估观察期指标, NULL 行不参与 SUM)
            "total_reasoning_tokens": (rows[b].total_reasoning_tokens or 0) if b in rows else 0,
            "avg_latency_ms": round(rows[b].avg_latency_ms or 0, 1) if b in rows else 0.0,
        }
        for b in buckets
    ]


@router.get("/api/usage/perf")
async def get_usage_perf(
    days: int = Query(7, ge=1, le=90),
    dim: str = Query("model"),
    session: AsyncSession = Depends(get_session),
):
    """V6.10 (2026-09-20): 性能统计 — 成功请求 (2xx/3xx) 的延迟分位 / 有效吞吐 / TTFT。

    V6.12 (2026-09-23): dim 扩 user | key (原 model | channel | account)。
    口径:
    - dim=user: caller 维 (NULL → "(未鉴权/legacy)")
    - dim=key: key 维 (key_id NULL → "(legacy/env)"; 同名 label 跨用户追加 username 消歧)
    - p50/p95 latency: nearest-rank (Python 侧, 配合 avg 看分布)
    - eff_tok_per_s: Σ output_tokens / Σ latency(秒) — 「有效吞吐」, 含 prefill
      时长, 大上下文请求会被 prefill 稀释, 横向对比需结合 avg_input_tokens
    - ttft_ms: avg(first_token_ms) 非空行均值, ttft_n 为采集覆盖数
      (first_token_ms 为 V6.10 新采集列, 部署初期覆盖率为 0, 列显示「—」)
    - cache_pct: 缓存读取 tokens / 总输入 (0 输入防护)
    """
    cutoff = datetime.now() - timedelta(days=days)

    if dim == "user":
        # caller 维: display_name 优先 (与成本页用户列一致)
        key_expr = func.coalesce(
            func.nullif(User.display_name, ""), User.username, "(未鉴权/legacy)"
        )
        rows = (
            await session.execute(
                select(
                    key_expr.label("key"),
                    UsageLog.latency_ms,
                    UsageLog.input_tokens,
                    UsageLog.output_tokens,
                    UsageLog.cache_read_input_tokens,
                    UsageLog.first_token_ms,
                )
                .join(User, UsageLog.caller_id == User.id, isouter=True)
                .where(
                    UsageLog.created_at >= cutoff,
                    UsageLog.status_code >= 200,
                    UsageLog.status_code < 400,
                )
            )
        ).all()
    elif dim == "key":
        # key 维: key_id 分组 + Python 侧 label 消歧 (含 legacy NULL key)
        key_rows = (
            await session.execute(
                select(
                    UsageLog.key_id,
                    ApiKey.label,
                    User.username,
                    UsageLog.latency_ms,
                    UsageLog.input_tokens,
                    UsageLog.output_tokens,
                    UsageLog.cache_read_input_tokens,
                    UsageLog.first_token_ms,
                )
                .join(ApiKey, UsageLog.key_id == ApiKey.id, isouter=True)
                .join(User, ApiKey.user_id == User.id, isouter=True)
                .where(
                    UsageLog.created_at >= cutoff,
                    UsageLog.status_code >= 200,
                    UsageLog.status_code < 400,
                )
            )
        ).all()
        label_map = _resolve_key_label_map(key_rows)
        groups: dict = {}
        for r in key_rows:
            key = label_map.get(r.key_id, "(legacy/env)")
            g = groups.setdefault(
                key,
                {"n": 0, "lats": [], "tot_in": 0, "tot_out": 0,
                 "cache_read": 0, "ttft": []},
            )
            g["n"] += 1
            if r.latency_ms is not None:
                g["lats"].append(r.latency_ms)
            g["tot_in"] += r.input_tokens or 0
            g["tot_out"] += r.output_tokens or 0
            g["cache_read"] += r.cache_read_input_tokens or 0
            if r.first_token_ms is not None:
                g["ttft"].append(r.first_token_ms)
        items = []
        for key, g in groups.items():
            tot_lat_s = sum(g["lats"]) / 1000.0
            items.append({
                "key": key,
                "n": g["n"],
                "avg_latency_ms": round(sum(g["lats"]) / len(g["lats"]), 1) if g["lats"] else None,
                "p50_latency_ms": _nearest_rank_percentile(g["lats"], 0.50),
                "p95_latency_ms": _nearest_rank_percentile(g["lats"], 0.95),
                "avg_input_tokens": round(g["tot_in"] / g["n"], 1),
                "avg_output_tokens": round(g["tot_out"] / g["n"], 1),
                "eff_tok_per_s": round(g["tot_out"] / tot_lat_s, 2) if tot_lat_s > 0 else 0.0,
                "cache_pct": round(100.0 * g["cache_read"] / g["tot_in"], 1) if g["tot_in"] else 0.0,
                "ttft_ms": round(sum(g["ttft"]) / len(g["ttft"]), 1) if g["ttft"] else None,
                "ttft_n": len(g["ttft"]),
            })
        items.sort(key=lambda it: it["n"], reverse=True)
        return {"days": days, "dim": dim, "items": items}
    else:
        dim_col = {
            "model": UsageLog.model,
            "channel": Channel.name,
            "account": Account.account_name,
        }
        col = dim_col.get(dim, UsageLog.model)
        rows = (
            await session.execute(
                select(
                    col.label("key"),
                    UsageLog.latency_ms,
                    UsageLog.input_tokens,
                    UsageLog.output_tokens,
                    UsageLog.cache_read_input_tokens,
                    UsageLog.first_token_ms,
                )
                .join(Channel, UsageLog.channel_id == Channel.id, isouter=True)
                .join(Account, UsageLog.account_id == Account.id, isouter=True)
                .where(
                    UsageLog.created_at >= cutoff,
                    UsageLog.status_code >= 200,
                    UsageLog.status_code < 400,
                )
            )
        ).all()

    groups: dict = {}
    for r in rows:
        key = r.key or "(未知)"
        g = groups.setdefault(
            key,
            {"n": 0, "lats": [], "tot_in": 0, "tot_out": 0,
             "cache_read": 0, "ttft": []},
        )
        g["n"] += 1
        if r.latency_ms is not None:
            g["lats"].append(r.latency_ms)
        g["tot_in"] += r.input_tokens or 0
        g["tot_out"] += r.output_tokens or 0
        g["cache_read"] += r.cache_read_input_tokens or 0
        if r.first_token_ms is not None:
            g["ttft"].append(r.first_token_ms)

    items = []
    for key, g in groups.items():
        tot_lat_s = sum(g["lats"]) / 1000.0
        items.append({
            "key": key,
            "n": g["n"],
            "avg_latency_ms": round(sum(g["lats"]) / len(g["lats"]), 1) if g["lats"] else None,
            "p50_latency_ms": _nearest_rank_percentile(g["lats"], 0.50),
            "p95_latency_ms": _nearest_rank_percentile(g["lats"], 0.95),
            "avg_input_tokens": round(g["tot_in"] / g["n"], 1),
            "avg_output_tokens": round(g["tot_out"] / g["n"], 1),
            "eff_tok_per_s": round(g["tot_out"] / tot_lat_s, 2) if tot_lat_s > 0 else 0.0,
            "cache_pct": round(100.0 * g["cache_read"] / g["tot_in"], 1) if g["tot_in"] else 0.0,
            "ttft_ms": round(sum(g["ttft"]) / len(g["ttft"]), 1) if g["ttft"] else None,
            "ttft_n": len(g["ttft"]),
        })
    items.sort(key=lambda it: it["n"], reverse=True)
    return {"days": days, "dim": dim, "items": items}


@router.get("/api/usage/by-user")
async def get_usage_by_user(
    days: int = Query(7, ge=1, le=90),
    session: AsyncSession = Depends(get_session),
):
    """V6.12 (2026-09-23): 按用户/Key 聚合用量 — 量视角 (用量页「用户与 Key 用量」卡数据源)。

    与成本页 /api/stats/per-user 分开维护:
    - 后者服务成本页按用户 tab (key 下钻过滤 legacy, 带成本列)
    - 此端点服务用量页 (key 级含 legacy/env 行 + totals, 不含成本列)

    key 级: key_id NULL → "(legacy/env)" (legacy/env key 流量单列, 不丢失);
    同名 label 跨用户时追加 (username) 消歧 (同 /api/requests 口径)。
    """
    cutoff = datetime.now() - timedelta(days=days)

    # 1) user 级聚合 (caller_id GROUP BY)
    user_rows = (
        await session.execute(
            select(
                UsageLog.caller_id,
                User.username,
                User.display_name,
                func.coalesce(func.count(UsageLog.id), 0).label("request_count"),
                func.coalesce(func.sum(UsageLog.input_tokens), 0).label("input_tokens"),
                func.coalesce(func.sum(UsageLog.output_tokens), 0).label("output_tokens"),
                func.coalesce(func.sum(UsageLog.reasoning_tokens), 0).label("reasoning_tokens"),
            )
            .outerjoin(User, UsageLog.caller_id == User.id)
            .where(UsageLog.created_at >= cutoff)
            .group_by(UsageLog.caller_id, User.username, User.display_name)
            .order_by(
                (func.sum(UsageLog.input_tokens) + func.sum(UsageLog.output_tokens)).desc()
            )
        )
    ).all()

    # 2) key 级聚合 (caller_id + key_id GROUP BY, 含 legacy: 不加 key_id isnot(None) 过滤)
    key_rows = (
        await session.execute(
            select(
                UsageLog.caller_id,
                UsageLog.key_id,
                ApiKey.label,
                User.username,
                func.coalesce(func.count(UsageLog.id), 0).label("request_count"),
                func.coalesce(func.sum(UsageLog.input_tokens), 0).label("input_tokens"),
                func.coalesce(func.sum(UsageLog.output_tokens), 0).label("output_tokens"),
                func.coalesce(func.sum(UsageLog.reasoning_tokens), 0).label("reasoning_tokens"),
            )
            .outerjoin(ApiKey, UsageLog.key_id == ApiKey.id)
            .outerjoin(User, ApiKey.user_id == User.id)
            .where(UsageLog.created_at >= cutoff)
            .group_by(UsageLog.caller_id, UsageLog.key_id, ApiKey.label, User.username)
        )
    ).all()
    key_label_map = _resolve_key_label_map(key_rows)

    # 3) 组装: key_map[caller_id] = [key_detail, ...]
    key_map: dict = {}
    for r in key_rows:
        cid = r.caller_id
        if cid not in key_map:
            key_map[cid] = []
        key_map[cid].append({
            "key_id": r.key_id,
            "label": key_label_map.get(r.key_id, "(legacy/env)"),
            "username": r.username,
            "request_count": r.request_count,
            "input_tokens": int(r.input_tokens or 0),
            "output_tokens": int(r.output_tokens or 0),
            "reasoning_tokens": int(r.reasoning_tokens or 0),
            "total_tokens": int((r.input_tokens or 0) + (r.output_tokens or 0)),
        })
    for keys in key_map.values():
        keys.sort(key=lambda k: k["total_tokens"], reverse=True)

    items = []
    for row in user_rows:
        items.append({
            "caller_id": row.caller_id,
            "username": row.username or "(未鉴权/legacy)",
            "display_name": row.display_name,
            "request_count": row.request_count,
            "input_tokens": int(row.input_tokens or 0),
            "output_tokens": int(row.output_tokens or 0),
            "reasoning_tokens": int(row.reasoning_tokens or 0),
            "total_tokens": int((row.input_tokens or 0) + (row.output_tokens or 0)),
            "keys": key_map.get(row.caller_id, []),
        })

    totals = {
        "request_count": sum(i["request_count"] for i in items),
        "input_tokens": sum(i["input_tokens"] for i in items),
        "output_tokens": sum(i["output_tokens"] for i in items),
        "reasoning_tokens": sum(i["reasoning_tokens"] for i in items),
        "total_tokens": sum(i["total_tokens"] for i in items),
    }
    return {"days": days, "totals": totals, "users": items}


@router.get("/api/usage/user-trend")
async def get_usage_user_trend(
    days: int = Query(7, ge=1, le=90),
    dim: str = Query("user", pattern="^(user|key)$"),
    session: AsyncSession = Depends(get_session),
):
    """V6.12 (2026-09-23): 按用户/Key 的用量趋势 (用量页 stacked bar 数据源)。

    - dim=user: 按 caller_id GROUP BY, 全保留 (≤ 少数几人)
    - dim=key: 按 key_id GROUP BY, top 8 系列 + 其余归 "其他" (series 过多不可读)
    - days=1 按小时分桶, 其余按日分桶 (同 usage/summary 口径);
      桶轴 Python 侧生成缺桶补零 (图表不断轴)
    - 双 metric 均返回: requests (请求数) + tokens (input+output)
    - series 按窗口内总 token 降序
    """
    cutoff = datetime.now() - timedelta(days=days)
    hourly = days == 1
    bucket = (
        func.strftime("%Y-%m-%d %H:00", UsageLog.created_at)
        if hourly else func.date(UsageLog.created_at)
    )

    if dim == "key":
        group_col = UsageLog.key_id
        rows = (
            await session.execute(
                select(
                    bucket.label("bucket"),
                    UsageLog.key_id,
                    func.count(UsageLog.id).label("request_count"),
                    func.coalesce(func.sum(UsageLog.input_tokens), 0).label("input_tokens"),
                    func.coalesce(func.sum(UsageLog.output_tokens), 0).label("output_tokens"),
                )
                .where(UsageLog.created_at >= cutoff)
                .group_by(bucket, UsageLog.key_id)
            )
        ).all()
        # key 显示名: key 表很小, 全表查一次 (同 /api/requests 口径)
        all_keys = (await session.execute(
            select(ApiKey.id.label("key_id"), ApiKey.label, User.username)
            .join(User, ApiKey.user_id == User.id, isouter=True)
        )).all()
        label_map = _resolve_key_label_map(all_keys)
    else:
        group_col = UsageLog.caller_id
        rows = (
            await session.execute(
                select(
                    bucket.label("bucket"),
                    UsageLog.caller_id,
                    func.count(UsageLog.id).label("request_count"),
                    func.coalesce(func.sum(UsageLog.input_tokens), 0).label("input_tokens"),
                    func.coalesce(func.sum(UsageLog.output_tokens), 0).label("output_tokens"),
                )
                .where(UsageLog.created_at >= cutoff)
                .group_by(bucket, UsageLog.caller_id)
            )
        ).all()
        # user 显示名: display_name 优先, NULL → "(未鉴权/legacy)"
        all_users = (await session.execute(
            select(User.id, User.username, User.display_name).order_by(User.id)
        )).all()
        label_map = {u.id: (u.display_name or u.username) for u in all_users}
        label_map[None] = "(未鉴权/legacy)"

    # 聚合原始数据: raw[(bucket, dim_id)] = {requests, tokens}
    raw: dict[tuple, dict] = {}
    dim_totals: dict = {}
    for r in rows:
        dim_id = r.key_id if dim == "key" else r.caller_id
        tot = int((r.input_tokens or 0) + (r.output_tokens or 0))
        k = (r.bucket, dim_id)
        if k not in raw:
            raw[k] = {"requests": 0, "tokens": 0}
        raw[k]["requests"] += r.request_count
        raw[k]["tokens"] += tot
        dim_totals[dim_id] = dim_totals.get(dim_id, 0) + tot

    # dim=key: top 8 系列 + 其余归 "其他"
    if dim == "key" and len(dim_totals) > 8:
        sorted_dims = sorted(dim_totals.items(), key=lambda x: x[1], reverse=True)
        top_ids = {d for d, _ in sorted_dims[:8]}
        merged: dict[tuple, dict] = {}
        for (b, did), m in raw.items():
            nid = did if did in top_ids else "__other__"
            nk = (b, nid)
            if nk not in merged:
                merged[nk] = {"requests": 0, "tokens": 0}
            merged[nk]["requests"] += m["requests"]
            merged[nk]["tokens"] += m["tokens"]
        raw = merged
        label_map["__other__"] = "其他"

    # 完整桶轴 (含两端截段桶), 时间升序 (画图用)
    now = datetime.now()
    buckets: list[str] = []
    if hourly:
        slot = cutoff.replace(minute=0, second=0, microsecond=0)
        while slot <= now:
            buckets.append(slot.strftime("%Y-%m-%d %H:00"))
            slot += timedelta(hours=1)
    else:
        day, today = cutoff.date(), now.date()
        while day <= today:
            buckets.append(day.isoformat())
            day += timedelta(days=1)
    bucket_idx = {b: i for i, b in enumerate(buckets)}

    # series 组装: 按 dim 总量降序, 桶内缺数据补零
    series_ids = sorted(dim_totals.keys(), key=lambda d: dim_totals[d], reverse=True)
    if dim == "key" and len(dim_totals) > 8:
        series_ids = series_ids[:8] + ["__other__"]
    series = []
    for sid in series_ids:
        req = [0] * len(buckets)
        tok = [0] * len(buckets)
        for (b, did), m in raw.items():
            if did == sid and b in bucket_idx:
                req[bucket_idx[b]] += m["requests"]
                tok[bucket_idx[b]] += m["tokens"]
        series.append({
            "key": label_map.get(sid, "(未知)"),
            "requests": req,
            "tokens": tok,
        })

    return {"days": days, "dim": dim, "buckets": buckets, "series": series}


@router.get("/api/usage/cost-by-model")
async def get_cost_by_model(
    days: int = Query(7, ge=1, le=90),
    session: AsyncSession = Depends(get_session),
):
    """V6.0 Phase 2: 按模型拆成本 (标价 vs 实付 vs 节省), 按标价降序"""
    cutoff = datetime.now() - timedelta(days=days)
    rows = (
        await session.execute(
            select(
                UsageLog.model,
                func.count(UsageLog.id).label("request_count"),
                func.coalesce(func.sum(UsageLog.input_tokens), 0).label("input_tokens"),
                func.coalesce(func.sum(UsageLog.output_tokens), 0).label("output_tokens"),
                func.coalesce(func.sum(UsageLog.cost_estimate), 0).label("cost_yuan"),
                func.coalesce(func.sum(UsageLog.list_cost_estimate), 0).label("list_cost_yuan"),
                func.count(UsageLog.list_cost_estimate).label("list_known_requests"),
            )
            .where(UsageLog.created_at >= cutoff)
            .group_by(UsageLog.model)
            .order_by(func.coalesce(func.sum(UsageLog.list_cost_estimate), 0).desc())
        )
    ).all()

    # 二趟: 标价已知行的实付合计 (keyed by model)
    priced = {
        r.model: float(r.cost_yuan_priced or 0)
        for r in (
            await session.execute(
                select(
                    UsageLog.model,
                    func.coalesce(func.sum(UsageLog.cost_estimate), 0).label("cost_yuan_priced"),
                )
                .where(UsageLog.created_at >= cutoff)
                .where(UsageLog.list_cost_estimate.isnot(None))
                .group_by(UsageLog.model)
            )
        ).all()
    }

    items = []
    for row in rows:
        item = {"model": row.model or "(未知模型)"}
        item.update(_cost_audit_row_dict(row, priced.get(row.model, 0.0)))
        items.append(item)
    return {"days": days, "totals": _cost_audit_totals(items), "items": items}


@router.get("/api/usage/cost-by-group")
async def get_cost_by_group(
    days: int = Query(7, ge=1, le=90),
    session: AsyncSession = Depends(get_session),
):
    """V6.0 Phase 2: 按请求组拆成本; NULL group_id = 精确模型路由"""
    cutoff = datetime.now() - timedelta(days=days)
    rows = (
        await session.execute(
            select(
                UsageLog.group_id,
                func.count(UsageLog.id).label("request_count"),
                func.coalesce(func.sum(UsageLog.input_tokens), 0).label("input_tokens"),
                func.coalesce(func.sum(UsageLog.output_tokens), 0).label("output_tokens"),
                func.coalesce(func.sum(UsageLog.cost_estimate), 0).label("cost_yuan"),
                func.coalesce(func.sum(UsageLog.list_cost_estimate), 0).label("list_cost_yuan"),
                func.count(UsageLog.list_cost_estimate).label("list_known_requests"),
            )
            .where(UsageLog.created_at >= cutoff)
            .group_by(UsageLog.group_id)
            .order_by(func.coalesce(func.sum(UsageLog.list_cost_estimate), 0).desc())
        )
    ).all()

    priced = {
        r.group_id: float(r.cost_yuan_priced or 0)
        for r in (
            await session.execute(
                select(
                    UsageLog.group_id,
                    func.coalesce(func.sum(UsageLog.cost_estimate), 0).label("cost_yuan_priced"),
                )
                .where(UsageLog.created_at >= cutoff)
                .where(UsageLog.list_cost_estimate.isnot(None))
                .group_by(UsageLog.group_id)
            )
        ).all()
    }

    items = []
    for row in rows:
        item = {"group_id": row.group_id or "(精确路由)"}
        item.update(_cost_audit_row_dict(row, priced.get(row.group_id, 0.0)))
        items.append(item)
    return {"days": days, "totals": _cost_audit_totals(items), "items": items}


@router.get("/api/usage/cost-by-channel")
async def get_cost_by_channel(
    days: int = Query(7, ge=1, le=90),
    session: AsyncSession = Depends(get_session),
):
    """V6.13 (2026-09-23): 按渠道拆成本 — 补成本页缺失的「渠道」维度。

    与另外三个维度同构: 回答"哪个渠道在花钱、免费渠道省了多少"。
    channel_id NULL (legacy) → "(未知渠道)"。
    """
    cutoff = datetime.now() - timedelta(days=days)
    rows = (
        await session.execute(
            select(
                UsageLog.channel_id,
                Channel.name.label("channel_name"),
                func.count(UsageLog.id).label("request_count"),
                func.coalesce(func.sum(UsageLog.input_tokens), 0).label("input_tokens"),
                func.coalesce(func.sum(UsageLog.output_tokens), 0).label("output_tokens"),
                func.coalesce(func.sum(UsageLog.cost_estimate), 0).label("cost_yuan"),
                func.coalesce(func.sum(UsageLog.list_cost_estimate), 0).label("list_cost_yuan"),
                func.count(UsageLog.list_cost_estimate).label("list_known_requests"),
            )
            .outerjoin(Channel, UsageLog.channel_id == Channel.id)
            .where(UsageLog.created_at >= cutoff)
            .group_by(UsageLog.channel_id, Channel.name)
            .order_by(func.coalesce(func.sum(UsageLog.list_cost_estimate), 0).desc())
        )
    ).all()

    priced = {
        r.channel_id: float(r.cost_yuan_priced or 0)
        for r in (
            await session.execute(
                select(
                    UsageLog.channel_id,
                    func.coalesce(func.sum(UsageLog.cost_estimate), 0).label("cost_yuan_priced"),
                )
                .where(UsageLog.created_at >= cutoff)
                .where(UsageLog.list_cost_estimate.isnot(None))
                .group_by(UsageLog.channel_id)
            )
        ).all()
    }

    items = []
    for row in rows:
        item = {
            "channel_id": row.channel_id,
            "channel_name": row.channel_name or "(未知渠道)",
        }
        item.update(_cost_audit_row_dict(row, priced.get(row.channel_id, 0.0)))
        items.append(item)
    return {"days": days, "totals": _cost_audit_totals(items), "items": items}


@router.get("/api/usage/cost-by-model-channels")
async def get_cost_by_model_channels(
    days: int = Query(7, ge=1, le=90),
    session: AsyncSession = Depends(get_session),
):
    """V6.13 (2026-09-23): 模型 × 渠道 交叉成本 — 供成本页「按模型」tab 展开下钻。

    同一模型可能挂多渠道 (如 glm-5.2 在免费渠道 vs 付费渠道), 单看模型行只是混合均价;
    展开到渠道才能回答"这个模型在哪买最便宜"。结构镜像 /api/stats/per-user 的 keys 下钻。

    响应: items[].channels[] (该模型的渠道明细, 按标价降序); totals 与 cost-by-model 一致。
    """
    cutoff = datetime.now() - timedelta(days=days)
    rows = (
        await session.execute(
            select(
                UsageLog.model,
                UsageLog.channel_id,
                Channel.name.label("channel_name"),
                func.count(UsageLog.id).label("request_count"),
                func.coalesce(func.sum(UsageLog.input_tokens), 0).label("input_tokens"),
                func.coalesce(func.sum(UsageLog.output_tokens), 0).label("output_tokens"),
                func.coalesce(func.sum(UsageLog.cost_estimate), 0).label("cost_yuan"),
                func.coalesce(func.sum(UsageLog.list_cost_estimate), 0).label("list_cost_yuan"),
                func.count(UsageLog.list_cost_estimate).label("list_known_requests"),
            )
            .outerjoin(Channel, UsageLog.channel_id == Channel.id)
            .where(UsageLog.created_at >= cutoff)
            .group_by(UsageLog.model, UsageLog.channel_id, Channel.name)
            .order_by(func.coalesce(func.sum(UsageLog.list_cost_estimate), 0).desc())
        )
    ).all()

    # 标价已知行的实付 (按 model+channel 二趟, 同成本审计口径)
    priced = {
        (r.model, r.channel_id): float(r.cost_yuan_priced or 0)
        for r in (
            await session.execute(
                select(
                    UsageLog.model,
                    UsageLog.channel_id,
                    func.coalesce(func.sum(UsageLog.cost_estimate), 0).label("cost_yuan_priced"),
                )
                .where(UsageLog.created_at >= cutoff)
                .where(UsageLog.list_cost_estimate.isnot(None))
                .group_by(UsageLog.model, UsageLog.channel_id)
            )
        ).all()
    }

    # 先按 model+channel 造行, 再聚成 model 级 items (含 channels[] 下钻)
    by_model: dict = {}
    for row in rows:
        child = {
            "channel_id": row.channel_id,
            "channel_name": row.channel_name or "(未知渠道)",
        }
        child.update(_cost_audit_row_dict(row, priced.get((row.model, row.channel_id), 0.0)))
        key = row.model
        if key not in by_model:
            by_model[key] = {"model": row.model or "(未知模型)", "channels": []}
        by_model[key]["channels"].append(child)

    items = []
    for item in by_model.values():
        children = item["channels"]
        items.append({
            "model": item["model"],
            # 模型级聚合 = 其渠道行求和 (与 cost-by-model 同值)
            "request_count": sum(c["request_count"] for c in children),
            "input_tokens": sum(c["input_tokens"] for c in children),
            "output_tokens": sum(c["output_tokens"] for c in children),
            "cost_yuan": round(sum(c["cost_yuan"] for c in children), 4),
            "list_cost_yuan": round(sum(c["list_cost_yuan"] for c in children), 4),
            "saved_yuan": round(sum(c["saved_yuan"] for c in children), 4),
            "list_known_requests": sum(c["list_known_requests"] for c in children),
            "channels": children,
        })
    items.sort(key=lambda it: it["list_cost_yuan"], reverse=True)
    return {"days": days, "totals": _cost_audit_totals(items), "items": items}


@router.get("/api/usage/cost-compare")
async def get_cost_compare(
    days: int = Query(7, ge=1, le=90),
    session: AsyncSession = Depends(get_session),
):
    """V6.13 (2026-09-23): 成本环比 — 当前窗口 vs 等长上一窗口 (KPI 环比箭头数据源)。

    维度无关 (全窗口聚合, 不做分组), 故成本页 4 个 tab 共用一份, 切 tab 不闪。
    窗口口径: current = [now-N, now], previous = [now-2N, now-N] (滚动, 非自然日)。
    """
    now = datetime.now()
    cur_start = now - timedelta(days=days)
    prev_start = now - timedelta(days=2 * days)

    async def _window_totals(start: datetime, end: datetime) -> dict:
        """窗口内 totals: 一次聚合 + 一次"标价已知行的实付"二趟 (同成本审计口径)"""
        row = (await session.execute(
            select(
                func.count(UsageLog.id).label("request_count"),
                func.coalesce(func.sum(UsageLog.input_tokens), 0).label("input_tokens"),
                func.coalesce(func.sum(UsageLog.output_tokens), 0).label("output_tokens"),
                func.coalesce(func.sum(UsageLog.cost_estimate), 0).label("cost_yuan"),
                func.coalesce(func.sum(UsageLog.list_cost_estimate), 0).label("list_cost_yuan"),
                func.count(UsageLog.list_cost_estimate).label("list_known_requests"),
            )
            .where(UsageLog.created_at >= start)
            .where(UsageLog.created_at < end)
        )).one()
        priced = float((await session.execute(
            select(func.coalesce(func.sum(UsageLog.cost_estimate), 0))
            .where(UsageLog.created_at >= start)
            .where(UsageLog.created_at < end)
            .where(UsageLog.list_cost_estimate.isnot(None))
        )).scalar() or 0)
        req = int(row.request_count)
        known = int(row.list_known_requests or 0)
        list_cost = float(row.list_cost_yuan or 0)
        return {
            "request_count": req,
            "input_tokens": int(row.input_tokens or 0),
            "output_tokens": int(row.output_tokens or 0),
            "cost_yuan": round(float(row.cost_yuan or 0), 4),
            "list_cost_yuan": round(list_cost, 4),
            "saved_yuan": round(list_cost - priced, 4),
            "list_known_requests": known,
            "list_coverage_pct": round(known / req * 100, 1) if req else 0.0,
        }

    return {
        "days": days,
        "current": await _window_totals(cur_start, now),
        "previous": await _window_totals(prev_start, cur_start),
    }


@router.get("/api/usage/cost-by-user")
async def get_cost_by_user(
    days: int = Query(7, ge=1, le=90),
    session: AsyncSession = Depends(get_session),
):
    """V6.0 Phase 2: 按调用方拆成本; NULL caller_id = 未鉴权/legacy"""
    cutoff = datetime.now() - timedelta(days=days)
    rows = (
        await session.execute(
            select(
                UsageLog.caller_id,
                User.username,
                User.display_name,
                func.count(UsageLog.id).label("request_count"),
                func.coalesce(func.sum(UsageLog.input_tokens), 0).label("input_tokens"),
                func.coalesce(func.sum(UsageLog.output_tokens), 0).label("output_tokens"),
                # V6.13 fix: 前端用户 tab 有「思考」列, 此前该端点不返回此字段 → 永远显示 —
                func.coalesce(func.sum(UsageLog.reasoning_tokens), 0).label("reasoning_tokens"),
                func.coalesce(func.sum(UsageLog.cost_estimate), 0).label("cost_yuan"),
                func.coalesce(func.sum(UsageLog.list_cost_estimate), 0).label("list_cost_yuan"),
                func.count(UsageLog.list_cost_estimate).label("list_known_requests"),
            )
            .outerjoin(User, UsageLog.caller_id == User.id)
            .where(UsageLog.created_at >= cutoff)
            .group_by(UsageLog.caller_id, User.username, User.display_name)
            .order_by(func.coalesce(func.sum(UsageLog.list_cost_estimate), 0).desc())
        )
    ).all()

    priced = {
        r.caller_id: float(r.cost_yuan_priced or 0)
        for r in (
            await session.execute(
                select(
                    UsageLog.caller_id,
                    func.coalesce(func.sum(UsageLog.cost_estimate), 0).label("cost_yuan_priced"),
                )
                .where(UsageLog.created_at >= cutoff)
                .where(UsageLog.list_cost_estimate.isnot(None))
                .group_by(UsageLog.caller_id)
            )
        ).all()
    }

    items = []
    for row in rows:
        item = {
            "caller_id": row.caller_id,
            "username": row.username or "(未鉴权/legacy)",
            "display_name": row.display_name,
        }
        item.update(_cost_audit_row_dict(row, priced.get(row.caller_id, 0.0)))
        # V6.13: 思考 token 仅 user tab 展示 (model/group 端点不查该列, 故不进共享行字典)
        item["reasoning_tokens"] = int(row.reasoning_tokens or 0)
        items.append(item)
    return {"days": days, "totals": _cost_audit_totals(items), "items": items}


@router.get("/api/usage/cost-trend")
async def get_cost_trend(
    days: int = Query(7, ge=1, le=90),
    session: AsyncSession = Depends(get_session),
):
    """V6.0 Phase 2: 成本趋势 (标价 vs 实付 vs 节省), 时间升序 (画图用)

    口径统一 (2026-09-13): days=1 按小时分桶 (近 24 小时分时), 其余按日;
    桶轴 Python 侧生成缺桶补零 — 图表不断轴。totals 仍只算窗口内真实数据,
    与 cost-by-* 端点可对账。
    """
    cutoff = datetime.now() - timedelta(days=days)
    hourly = days == 1
    bucket = (
        func.strftime("%Y-%m-%d %H:00", UsageLog.created_at)
        if hourly else func.date(UsageLog.created_at)
    )
    rows = {
        r.date: r
        for r in (
            await session.execute(
                select(
                    bucket.label("date"),
                    func.count(UsageLog.id).label("request_count"),
                    func.coalesce(func.sum(UsageLog.input_tokens), 0).label("input_tokens"),
                    func.coalesce(func.sum(UsageLog.output_tokens), 0).label("output_tokens"),
                    func.coalesce(func.sum(UsageLog.cost_estimate), 0).label("cost_yuan"),
                    func.coalesce(func.sum(UsageLog.list_cost_estimate), 0).label("list_cost_yuan"),
                    func.count(UsageLog.list_cost_estimate).label("list_known_requests"),
                )
                .where(UsageLog.created_at >= cutoff)
                .group_by(bucket)
            )
        ).all()
    }

    priced = {
        r.date: float(r.cost_yuan_priced or 0)
        for r in (
            await session.execute(
                select(
                    bucket.label("date"),
                    func.coalesce(func.sum(UsageLog.cost_estimate), 0).label("cost_yuan_priced"),
                )
                .where(UsageLog.created_at >= cutoff)
                .where(UsageLog.list_cost_estimate.isnot(None))
                .group_by(bucket)
            )
        ).all()
    }

    # 完整桶轴 (含两端截段桶), 补零行保证图上 x 轴连续
    now = datetime.now()
    buckets = []
    if hourly:
        slot = cutoff.replace(minute=0, second=0, microsecond=0)
        while slot <= now:
            buckets.append(slot.strftime("%Y-%m-%d %H:00"))
            slot += timedelta(hours=1)
    else:
        day, today = cutoff.date(), now.date()
        while day <= today:
            buckets.append(day.isoformat())
            day += timedelta(days=1)

    items = []
    for b in buckets:
        if b in rows:
            item = {"date": b}
            item.update(_cost_audit_row_dict(rows[b], priced.get(b, 0.0)))
        else:
            item = {
                "date": b, "request_count": 0, "input_tokens": 0, "output_tokens": 0,
                "cost_yuan": 0.0, "list_cost_yuan": 0.0, "saved_yuan": 0.0,
                "list_known_requests": 0,
            }
        items.append(item)
    return {"days": days, "totals": _cost_audit_totals(items), "items": items}


@router.get("/api/data-freshness")
async def get_data_freshness(session: AsyncSession = Depends(get_session)):
    """阶段2 (2026-08-14): APScheduler job 数据新鲜度

    ⚠️ 2026-11-04 晚: 前端"数据新鲜度"卡已并入"调度任务健康"卡
    (/api/jobs/health 现含 health 分级 + last_success_ago, 一次请求渲染全部)。
    本端点保留向后兼容 (docs/dev/api.md 有档), 看板不再调用。

    读 job_health 表, 按 last_success_at 倒序, 返回每个 job 的
    last_success / last_error / 距今多久 / total_runs / total_failures.
    """
    from datetime import datetime
    from db.models import JobHealth

    now = datetime.now()
    # aliy-hy 生产 SQLite 3.26 (<3.30) 不支持 NULLS LAST 语法 → 用 IS NULL 布尔列模拟 (NULL 排最后)
    rows = (await session.execute(
        select(JobHealth).order_by(
            JobHealth.last_success_at.is_(None),
            JobHealth.last_success_at.desc(),
        )
    )).scalars().all()

    def time_ago(dt: Optional[datetime]) -> Optional[str]:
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

    return {
        "now": now.isoformat(),
        "jobs": [
            {
                "job_id": r.job_id,
                "last_run_at": r.last_run_at.isoformat() if r.last_run_at else None,
                "last_run_ago": time_ago(r.last_run_at),
                "last_success_at": r.last_success_at.isoformat() if r.last_success_at else None,
                "last_success_ago": time_ago(r.last_success_at),
                "last_error_at": r.last_error_at.isoformat() if r.last_error_at else None,
                "last_error_ago": time_ago(r.last_error_at),
                "last_error_msg": (r.last_error_msg or "")[:200] if r.last_error_msg else None,
                "last_duration_ms": r.last_duration_ms,
                "total_runs": r.total_runs or 0,
                "total_successes": r.total_successes or 0,
                "total_failures": r.total_failures or 0,
                # 健康度: "healthy" (last_success < 1d) / "warning" (1-3d) / "stale" (>3d) / "unknown" (没成功过)
                "health": (
                    "healthy" if r.last_success_at and (now - r.last_success_at).total_seconds() < 86400
                    else "warning" if r.last_success_at and (now - r.last_success_at).total_seconds() < 3 * 86400
                    else "stale" if r.last_success_at
                    else "unknown"
                ),
            }
            for r in rows
        ],
    }


@router.get("/api/cache/stats")
async def get_cache_stats(days: int = 7, session: AsyncSession = Depends(get_session)):
    """阶段1 (2026-08-14): prompt cache 节省成本统计

    聚合最近 N 天 usage_logs 的 cached_input_tokens + price_snapshots.cached_input_price
    计算:
    - 总 input tokens / cache hit tokens / hit rate
    - 按 cache 价 vs 普通价的差额算"节省金额"

    Returns:
        {
            "period_days": 7,
            "total_input_tokens": int,
            "total_cached_tokens": int,
            "hit_rate_pct": float,
            "saved_cost_cny": float,           # 节省金额 (元)
            "by_channel": [
                {"channel_id": int, "channel_name": str,
                 "input_tokens": int, "cached_tokens": int,
                 "hit_rate_pct": float, "saved_cost_cny": float}
            ],
            "by_model": [
                {"model": str, "input_tokens": int, "cached_tokens": int,
                 "hit_rate_pct": float, "saved_cost_cny": float}
            ],
        }
    """
    from datetime import datetime, timedelta

    # 计算时间窗口 (UTC 偏移不考虑, db 存的是本地 time)
    cutoff = datetime.now() - timedelta(days=days)

    # P3 fix (2026-08-21): cached tokens 纳入 Anthropic 风格 cache_read
    # (一行日志要么 OpenAI 风格 cached_input_tokens 要么 Anthropic 风格
    #  cache_read_input_tokens, 相加不会双算; cache_creation 是写缓存成本,
    #  不算"节省"故不纳入)
    cache_tokens_expr = func.coalesce(
        func.coalesce(UsageLog.cached_input_tokens, 0)
        + func.coalesce(UsageLog.cache_read_input_tokens, 0),
        0,
    )
    # V6.13: 按 (channel, model) 聚合 — 原子粒度, 渠道级/模型级都从它汇总
    detail_rows = (
        await session.execute(
            select(
                UsageLog.channel_id,
                Channel.name.label("channel_name"),
                UsageLog.model,
                func.coalesce(func.sum(UsageLog.input_tokens), 0).label("input_tokens"),
                func.coalesce(func.sum(cache_tokens_expr), 0).label("cached_tokens"),
            )
            .outerjoin(Channel, UsageLog.channel_id == Channel.id)
            .where(UsageLog.created_at >= cutoff)
            .group_by(UsageLog.channel_id, Channel.name, UsageLog.model)
        )
    ).all()

    # 价格表 → (渠道,模型) 缓存价查找表 (effective_from 升序: 新价后写覆盖旧价)
    price_rows = (
        await session.execute(
            select(
                PriceSnapshot.channel_id,
                PriceSnapshot.model,
                PriceSnapshot.input_price,
                PriceSnapshot.cached_input_price,
            ).order_by(PriceSnapshot.effective_from.asc(), PriceSnapshot.id.asc())
        )
    ).all()
    ch_model_prices, model_prices = _build_cache_price_maps(price_rows)

    # 逐 (渠道,模型) 算节省 (计费一致口径), 再向上汇总到渠道/模型
    ch_agg: dict = {}
    model_agg: dict = {}
    for row in detail_rows:
        cached_t = int(row.cached_tokens or 0)
        input_t = int(row.input_tokens or 0)
        saved, priced = _cache_saved_yuan(
            ch_model_prices, model_prices, row.channel_id, row.model, cached_t)

        c = ch_agg.setdefault(row.channel_id, {
            "channel_id": row.channel_id,
            "channel_name": row.channel_name or "(未知渠道)",
            "input_tokens": 0, "cached_tokens": 0,
            "saved_cost_cny": 0.0, "priced_cached_tokens": 0,
        })
        c["input_tokens"] += input_t
        c["cached_tokens"] += cached_t
        c["saved_cost_cny"] += saved
        if priced:
            c["priced_cached_tokens"] += cached_t

        m = model_agg.setdefault(row.model, {
            "model": row.model or "(未知模型)",
            "input_tokens": 0, "cached_tokens": 0,
            "saved_cost_cny": 0.0, "priced_cached_tokens": 0,
        })
        m["input_tokens"] += input_t
        m["cached_tokens"] += cached_t
        m["saved_cost_cny"] += saved
        if priced:
            m["priced_cached_tokens"] += cached_t

    def _pct(part: float, whole: float) -> float:
        """百分比 (分母 0 防护)"""
        return round(part / whole * 100, 1) if whole > 0 else 0.0

    by_channel = []
    for k in sorted(ch_agg.keys(), key=lambda x: -ch_agg[x]["cached_tokens"]):
        agg = ch_agg[k]
        by_channel.append({
            "channel_id": k,
            "channel_name": agg["channel_name"],
            "input_tokens": agg["input_tokens"],
            "cached_tokens": agg["cached_tokens"],
            "hit_rate_pct": _pct(agg["cached_tokens"], agg["input_tokens"]),
            "saved_cost_cny": round(agg["saved_cost_cny"], 4),
            "priced_pct": _pct(agg["priced_cached_tokens"], agg["cached_tokens"]),
        })

    by_model = []
    for k in sorted(model_agg.keys(), key=lambda x: -model_agg[x]["cached_tokens"])[:10]:
        agg = model_agg[k]
        by_model.append({
            "model": k,
            "input_tokens": agg["input_tokens"],
            "cached_tokens": agg["cached_tokens"],
            "hit_rate_pct": _pct(agg["cached_tokens"], agg["input_tokens"]),
            "saved_cost_cny": round(agg["saved_cost_cny"], 4),
            "priced_pct": _pct(agg["priced_cached_tokens"], agg["cached_tokens"]),
        })

    # 总计 (节省 = 各渠道各模型计费差额之和; 只统计有缓存价的命中 token)
    total_input = sum(v["input_tokens"] for v in ch_agg.values())
    total_cached = sum(v["cached_tokens"] for v in ch_agg.values())
    priced_cached = sum(v["priced_cached_tokens"] for v in ch_agg.values())
    total_saved = sum(v["saved_cost_cny"] for v in ch_agg.values())

    return {
        "period_days": days,
        "total_input_tokens": total_input,
        "total_cached_tokens": total_cached,
        "hit_rate_pct": _pct(total_cached, total_input),
        "saved_cost_cny": round(total_saved, 4),
        "priced_pct": _pct(priced_cached, total_cached),
        "priced_cached_tokens": priced_cached,
        "by_channel": by_channel,
        "by_model": by_model,
    }


@router.get("/api/stats/group_routing")
async def get_group_routing_stats(days: int = 7, session: AsyncSession = Depends(get_session)):
    """Phase 3.A: 按 group_id 聚合命中率分布

    背景:
    - Agent 改 model="tier:balanced" 后, AIMC 会按价格/可用性自动选最优具体 model
    - 用户/人想看: 7 天内 tier:balanced 实际命中了哪些 model (deepseek/qwen/...)?
    - 数据源: usage_logs.group_id (NULL 表示精确模型路由)

    返回:
    - groups[]: 每个 group 的请求数 + 实际 model 分布 + 渠道分布
    - unmatched: 精确模型路由 (group_id NULL) 的请求
    - summary: 总览数字
    """
    from datetime import datetime, timedelta
    # usage_logs.created_at 存本地时间 (V6.4.1 全库统一), cutoff 须用本地 now 匹配
    cutoff = datetime.now() - timedelta(days=days)

    # 1) 按 group_id + model 聚合 (只统计 group_id 非 NULL)
    stmt = (
        select(
            UsageLog.group_id,
            UsageLog.model,
            UsageLog.channel_id,
            func.count(UsageLog.id).label("count"),
            func.sum(UsageLog.cost_estimate).label("total_cost"),
        )
        .where(UsageLog.created_at >= cutoff)
        .where(UsageLog.group_id.isnot(None))
        .group_by(UsageLog.group_id, UsageLog.model, UsageLog.channel_id)
    )
    rows = (await session.execute(stmt)).all()

    # 2) 反向 join channel name
    ch_ids = {row.channel_id for row in rows if row.channel_id is not None}
    ch_name_map: dict[int, str] = {}
    if ch_ids:
        ch_rows = (await session.execute(
            select(Channel.id, Channel.name).where(Channel.id.in_(ch_ids))
        )).all()
        ch_name_map = {r.id: r.name for r in ch_rows}

    # 3) 按 group_id 聚合
    by_group: dict[str, dict] = {}
    for row in rows:
        g = by_group.setdefault(row.group_id, {
            "group_id": row.group_id,
            "request_count": 0,
            "model_distribution": {},
            "channels_used": set(),
            "total_cost": 0.0,
        })
        g["request_count"] += row.count
        g["model_distribution"][row.model] = g["model_distribution"].get(row.model, 0) + row.count
        if row.channel_id and row.channel_id in ch_name_map:
            g["channels_used"].add(ch_name_map[row.channel_id])
        g["total_cost"] += (row.total_cost or 0.0)

    # 4) 转 list + 算 percentage
    groups_out = []
    for g in by_group.values():
        total = g["request_count"]
        dist = sorted(
            [
                {
                    "model": m,
                    "count": c,
                    "percentage": round(c / total * 100, 1) if total else 0.0,
                }
                for m, c in g["model_distribution"].items()
            ],
            key=lambda x: -x["count"],
        )
        groups_out.append({
            "group_id": g["group_id"],
            "request_count": total,
            "model_distribution": dist,
            "channels_used": sorted(g["channels_used"]),
            "total_cost": round(g["total_cost"], 4),
        })
    groups_out.sort(key=lambda x: -x["request_count"])

    # 5) unmatched: group_id 为 NULL 的精确模型路由
    # V6.5 S8 (production-review): 总量改不带 limit 的 count — 旧实现先
    # limit(20) 再对截断行求和, 精确路由 distinct model > 20 时 total/
    # exact/group_routed_pct 分母全部偏小 → 路由成功率被高估 (30d 实证
    # distinct=27>20 已触发)。limit(20) 仅用于 top_models 展示。
    unmatched_total = await session.scalar(
        select(func.count(UsageLog.id))
        .where(UsageLog.created_at >= cutoff)
        .where(UsageLog.group_id.is_(None))
    ) or 0
    stmt2 = (
        select(
            UsageLog.model,
            func.count(UsageLog.id).label("count"),
        )
        .where(UsageLog.created_at >= cutoff)
        .where(UsageLog.group_id.is_(None))
        .where(UsageLog.model.isnot(None))
        .group_by(UsageLog.model)
        .order_by(func.count(UsageLog.id).desc())
        .limit(20)
    )
    unmatched_rows = (await session.execute(stmt2)).all()
    # V6.5 S8: unmatched_total 已改为上方不带 limit 的 count (sum 语义废弃)

    # 6) 总览 summary
    total_requests = sum(g["request_count"] for g in groups_out) + unmatched_total

    return {
        "days": days,
        "cutoff": cutoff.isoformat(),
        "summary": {
            "total_requests": total_requests,
            "group_routed_requests": sum(g["request_count"] for g in groups_out),
            "exact_model_requests": unmatched_total,
            "group_routed_pct": round(
                sum(g["request_count"] for g in groups_out) / total_requests * 100, 1
            ) if total_requests else 0.0,
        },
        "groups": groups_out,
        "unmatched": {
            "request_count": unmatched_total,
            "top_models": [
                {"model": r.model, "count": r.count} for r in unmatched_rows
            ],
        },
    }


@router.get("/api/stats/per-user")
async def get_per_user_usage(
    days: int = Query(7, ge=1, le=90),
    session: AsyncSession = Depends(get_session),
):
    """V4.8: 按人聚合用量 (caller_id GROUP BY)

    LEFT JOIN users, NULL caller_id 归为 "(未鉴权/legacy)"。

    V4.8.1: 增加 per-key label 下钻 — 每个用户行内嵌 keys 数组,
    包含该用户各 api_key 的 label + 用量明细。支持前端展开行查看。
    """
    cutoff = datetime.now() - timedelta(days=days)

    # 1. 用户级聚合 (现有逻辑)
    user_stmt = (
        select(
            UsageLog.caller_id,
            User.username,
            User.display_name,
            func.coalesce(func.count(UsageLog.id), 0).label("request_count"),
            func.coalesce(func.sum(UsageLog.input_tokens), 0).label("input_tokens"),
            func.coalesce(func.sum(UsageLog.output_tokens), 0).label("output_tokens"),
            func.coalesce(func.sum(UsageLog.reasoning_tokens), 0).label("reasoning_tokens"),
            func.coalesce(func.sum(UsageLog.cost_estimate), 0).label("total_cost"),
        )
        .outerjoin(User, UsageLog.caller_id == User.id)
        .where(UsageLog.created_at >= cutoff)
        .group_by(UsageLog.caller_id, User.username, User.display_name)
        .order_by(
            (func.sum(UsageLog.input_tokens) + func.sum(UsageLog.output_tokens)).desc()
        )
    )
    user_rows = (await session.execute(user_stmt)).all()

    # 2. key 级聚合 (按 caller_id + key_id GROUP BY, LEFT JOIN api_keys 取 label)
    key_stmt = (
        select(
            UsageLog.caller_id,
            UsageLog.key_id,
            ApiKey.label,
            func.coalesce(func.count(UsageLog.id), 0).label("request_count"),
            func.coalesce(func.sum(UsageLog.input_tokens), 0).label("input_tokens"),
            func.coalesce(func.sum(UsageLog.output_tokens), 0).label("output_tokens"),
            func.coalesce(func.sum(UsageLog.reasoning_tokens), 0).label("reasoning_tokens"),
            func.coalesce(func.sum(UsageLog.cost_estimate), 0).label("total_cost"),
        )
        .outerjoin(ApiKey, UsageLog.key_id == ApiKey.id)
        .where(UsageLog.created_at >= cutoff)
        .where(UsageLog.key_id.isnot(None))
        .group_by(UsageLog.caller_id, UsageLog.key_id, ApiKey.label)
    )
    key_rows = (await session.execute(key_stmt)).all()

    # 3. 组装: key_map[caller_id] = [key_detail, ...]
    key_map: dict[int, list] = {}
    for row in key_rows:
        cid = row.caller_id
        if cid not in key_map:
            key_map[cid] = []
        key_map[cid].append({
            "key_id": row.key_id,
            "label": row.label or "(无标签)",
            "request_count": row.request_count,
            "input_tokens": int(row.input_tokens or 0),
            "output_tokens": int(row.output_tokens or 0),
            "reasoning_tokens": int(row.reasoning_tokens or 0),  # V6.x 观察期指标
            "total_tokens": int((row.input_tokens or 0) + (row.output_tokens or 0)),
            "total_cost": round(float(row.total_cost or 0), 4),
        })

    items = []
    for row in user_rows:
        items.append({
            "caller_id": row.caller_id,
            "username": row.username or "(未鉴权/legacy)",
            "display_name": row.display_name,
            "request_count": row.request_count,
            "input_tokens": int(row.input_tokens or 0),
            "output_tokens": int(row.output_tokens or 0),
            "reasoning_tokens": int(row.reasoning_tokens or 0),  # V6.x 观察期指标
            "total_tokens": int((row.input_tokens or 0) + (row.output_tokens or 0)),
            "total_cost": round(float(row.total_cost or 0), 4),
            "keys": key_map.get(row.caller_id, []),
        })
    return {"count": len(items), "days": days, "items": items}


@router.get("/api/requests")
async def list_requests(
    days: int = Query(7, ge=1, le=30),
    status: str = Query("all", pattern="^(all|ok|error)$"),
    model: str = Query(None, max_length=100),
    channel_id: int = Query(None, ge=1),
    key_id: int = Query(None, ge=1),
    caller_id: int = Query(None, ge=1),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    session: AsyncSession = Depends(get_session),
):
    """请求日志明细 (usage_logs), 状态/model/渠道/key 过滤 + 分页, 时间倒序。

    V6.3 F2: model 支持模糊匹配 (LIKE %model%), 如 model=glm 收窄到 glm 系。
    V6.12: caller_id 按用户过滤 (用量页用户维度下钻联动)。
    """
    # usage_logs.created_at 存本地时间 (V6.4.1 全库统一), cutoff 须用本地 now 匹配
    cutoff = datetime.now() - timedelta(days=days)
    conds = [UsageLog.created_at >= cutoff]
    if status == "ok":
        conds.append(UsageLog.status_code < 400)
    elif status == "error":
        conds.append(UsageLog.status_code >= 400)
    if model:
        conds.append(UsageLog.model.like(f"%{model}%"))
    if channel_id:
        conds.append(UsageLog.channel_id == channel_id)
    if key_id:
        conds.append(UsageLog.key_id == key_id)
    if caller_id:
        conds.append(UsageLog.caller_id == caller_id)

    base = select(UsageLog).where(*conds)
    total = (await session.execute(
        select(func.count()).select_from(base.subquery())
    )).scalar() or 0

    rows = (await session.execute(
        base.order_by(UsageLog.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )).scalars().all()

    # 反向 join channel name (同 group_routing 惯例)
    ch_ids = {r.channel_id for r in rows if r.channel_id is not None}
    ch_name_map: dict[int, str] = {}
    if ch_ids:
        ch_rows = (await session.execute(
            select(Channel.id, Channel.name).where(Channel.id.in_(ch_ids))
        )).all()
        ch_name_map = {r.id: r.name for r in ch_rows}

    # 反向 join account name (一渠道多账号: 该请求走了哪个上游账号)
    acc_ids = {r.account_id for r in rows if r.account_id is not None}
    acc_name_map: dict[int, str] = {}
    if acc_ids:
        acc_rows = (await session.execute(
            select(Account.id, Account.account_name).where(Account.id.in_(acc_ids))
        )).all()
        acc_name_map = {r.id: r.account_name for r in acc_rows}

    # key 显示名: label (缺 label 用 prefix); key 身份 = 用户 + label 两层,
    # 同名 label 归属不同用户时追加 username 消歧 (key 表很小, 全表查一次)
    key_rows = (await session.execute(
        select(ApiKey.id, ApiKey.label, ApiKey.key_prefix, User.username)
        .join(User, ApiKey.user_id == User.id, isouter=True)
    )).all()
    label_owners: dict = {}
    for r in key_rows:
        base = r.label or r.key_prefix
        if base and r.username:
            label_owners.setdefault(base, set()).add(r.username)
    key_label_map: dict = {}
    for r in key_rows:
        base = r.label or r.key_prefix or (r.username or "")
        if not base:
            continue
        if r.username and len(label_owners.get(base, set())) > 1:
            key_label_map[r.id] = f"{base} ({r.username})"
        else:
            key_label_map[r.id] = base

    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "days": days,
        "model": model,
        "channel_id": channel_id,
        "key_id": key_id,
        "caller_id": caller_id,
        "items": [
            {
                "id": r.id,
                "created_at": r.created_at.isoformat() if r.created_at else None,
                "model": r.model,
                "channel_name": ch_name_map.get(r.channel_id),
                "account_name": acc_name_map.get(r.account_id),  # 一渠道多账号: 上游服务账号
                "group_id": r.group_id,
                "key_label": key_label_map.get(r.key_id) if r.key_id else None,
                "status_code": r.status_code,
                "latency_ms": r.latency_ms,
                "input_tokens": r.input_tokens or 0,
                "output_tokens": r.output_tokens or 0,
                "cached_tokens": r.cached_input_tokens or 0,
                "reasoning_tokens": r.reasoning_tokens,  # V6.x: None=上游未返回
                "first_token_ms": r.first_token_ms,  # V6.10: TTFT, None=未采集/非流式/错误流
                "cost_yuan": r.cost_estimate,
                "list_cost_yuan": r.list_cost_estimate,
                "error_code": r.error_code,
                # V6.18 (2026-10-22): 错误分类 + 失败链 (落库后看板可见)
                "error_type": r.error_type,
                "error_msg": r.error_msg,
                "failed_channels": r.failed_channels,
            }
            for r in rows
        ],
    }


@router.get("/api/requests/{req_id}/transcript")
async def get_request_transcript(req_id: int, session: AsyncSession = Depends(get_session)):
    """请求转录 (发给上游的 request body + 响应 body), 排障用。

    transcripts 与 usage_logs 无外键关联 (fire-and-forget 写入),
    按 model + 写入时间窗 [-5s, +10min] 最近匹配, best-effort。
    """
    log = (await session.execute(
        select(UsageLog).where(UsageLog.id == req_id)
    )).scalar_one_or_none()
    if log is None:
        raise HTTPException(status_code=404, detail="usage_log not found")

    # 上游服务账号 (一渠道多账号; legacy 行 account_id 为 NULL)
    account_name = None
    if log.account_id is not None:
        account_name = (await session.execute(
            select(Account.account_name).where(Account.id == log.account_id)
        )).scalar_one_or_none()

    if log.created_at is None or not log.model:
        return {
            "usage_log_id": req_id, "matched": False, "truncated": False,
            "request_body": None, "response_body": None, "transcript_created_at": None,
            "account_name": account_name,
            # V6.18 (2026-10-22): 错误分类 + 失败链
            "error_type": log.error_type,
            "error_msg": log.error_msg,
            "failed_channels": log.failed_channels,
        }

    win_start = log.created_at - timedelta(seconds=5)
    win_end = log.created_at + timedelta(minutes=10)
    tr = (await session.execute(
        select(RequestTranscript)
        .where(RequestTranscript.model == log.model)
        .where(RequestTranscript.created_at >= win_start)
        .where(RequestTranscript.created_at <= win_end)
        .order_by(RequestTranscript.created_at.desc())
        .limit(1)
    )).scalar_one_or_none()

    req_body = tr.request_body if tr else None
    resp_body = tr.response_body if tr else None
    truncated = bool(req_body and len(req_body) > _TRANSCRIPT_CLIP) or bool(
        resp_body and len(resp_body) > _TRANSCRIPT_CLIP)
    if req_body and len(req_body) > _TRANSCRIPT_CLIP:
        req_body = req_body[:_TRANSCRIPT_CLIP]
    if resp_body and len(resp_body) > _TRANSCRIPT_CLIP:
        resp_body = resp_body[:_TRANSCRIPT_CLIP]
    return {
        "usage_log_id": req_id,
        "matched": tr is not None,
        "transcript_created_at": tr.created_at.isoformat() if tr and tr.created_at else None,
        "request_body": req_body,
        "response_body": resp_body,
        "truncated": truncated,
        "account_name": account_name,
        # V6.18 (2026-10-22): 错误分类 + 失败链 (排障时直接看到断在哪一跳)
        "error_type": log.error_type,
        "error_msg": log.error_msg,
        "failed_channels": log.failed_channels,
    }
