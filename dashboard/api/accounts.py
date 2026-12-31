"""Dashboard 账号 / 冷却 / 待处理端点 (C1 拆分自 dashboard/routes.py)"""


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
    _account_to_dict,
    _lookup_channel_info,
    _parse_iso_datetime,
    _probe_one_now,
    _record_cooldown_events,
    _set_account_status,
)


router = APIRouter()


@router.get("/api/cooldown")
async def get_cooldown_status():
    """V4.8.7 P7: 渠道冷却状态快照 — 让用户看到哪些 account 被冷却了

    返回 cooldown_manager.snapshot() 的增强版, 通过 router cache 反查 channel_name + account_name.
    """
    from gateway.cooldown import cooldown_manager
    from gateway.router import route_engine

    raw = cooldown_manager.snapshot()
    result = []
    for aid, state in raw.items():
        ch_info = None
        for ch in route_engine._channels_cache:
            if ch.get("account_id") == aid:
                ch_info = ch
                break
        result.append({
            "account_id": aid,
            "channel_name": ch_info["name"] if ch_info else "?",
            "account_name": ch_info.get("account_name", "") if ch_info else "",
            **state,
        })
    return result


@router.get("/api/pending-summary")
async def get_pending_summary(
    exclude_transient: bool = Query(False, description="V6.3.1: 顶栏 badge 传 true — 不把瞬时冷却计入 total/items (仍落事件流水)"),
    session: AsyncSession = Depends(get_session),
):
    """V4.9: 聚合 dashboard '🔴 待处理(N)' tab 所需的项

    返回每个 category 的 count + 跳转锚点 + 最新 3 条示例

    V6.3.1 (2026-09-06): 瞬时冷却 (cooldown_degraded) 15~60s 自愈, badge 30s 轮询
    与 ops 60s 轮询共用本端点导致 "badge 有数、进页已空" 的竞态。方案:
    - 顶栏 badge 调用时带 exclude_transient=true, 只数持久项 (needs_human/人工禁用)
    - 无论 exclude 与否, 观察到非零瞬时冷却都会写 cooldown_events 流水 (去重:
      同账号 cooldown_until 与最近一条流水相同则跳过 — 同 episode 不重复落库)
    """
    from gateway.cooldown import cooldown_manager
    from gateway.router import route_engine

    items: list[dict] = []
    total = 0

    # === 1. needs_human = quota_exhausted ===
    quota_aids = [aid for aid, s in cooldown_manager.snapshot().items()
                  if s.get("needs_human") and s.get("last_error_type") == "quota_exhausted"
                  and not s.get("manual_disabled")]
    quota_examples = []
    for aid in quota_aids[:3]:
        s = cooldown_manager.snapshot()[aid]
        ch_info = _lookup_channel_info(route_engine, aid)
        quota_examples.append({
            "account_id": aid,
            "channel": ch_info["name"] if ch_info else "?",
            "account_name": ch_info.get("account_name", "") if ch_info else "",
            "error_msg": s.get("last_error_msg", "")[:120],
            "since": s.get("first_failure_at"),
        })
    if quota_aids:
        items.append({
            "category": "needs_human_quota",
            "count": len(quota_aids),
            "severity": "danger",
            "label": "💰 余额不足",
            "anchor": "accounts-meta",
            "examples": quota_examples,
        })
        total += len(quota_aids)

    # === 2. needs_human = auth_failed ===
    auth_aids = [aid for aid, s in cooldown_manager.snapshot().items()
                 if s.get("needs_human") and s.get("last_error_type") == "auth_failed"
                 and not s.get("manual_disabled")]
    auth_examples = []
    for aid in auth_aids[:3]:
        s = cooldown_manager.snapshot()[aid]
        ch_info = _lookup_channel_info(route_engine, aid)
        auth_examples.append({
            "account_id": aid,
            "channel": ch_info["name"] if ch_info else "?",
            "account_name": ch_info.get("account_name", "") if ch_info else "",
            "error_msg": s.get("last_error_msg", "")[:120],
        })
    if auth_aids:
        items.append({
            "category": "needs_human_auth",
            "count": len(auth_aids),
            "severity": "danger",
            "label": "🔑 Key 失效",
            "anchor": "accounts-meta",
            "examples": auth_examples,
        })
        total += len(auth_aids)

    # === 3. needs_human = model_unsupported ===
    model_aids = [aid for aid, s in cooldown_manager.snapshot().items()
                  if s.get("needs_human") and s.get("last_error_type") == "model_unsupported"
                  and not s.get("manual_disabled")]
    if model_aids:
        examples = []
        for aid in model_aids[:3]:
            s = cooldown_manager.snapshot()[aid]
            ch_info = _lookup_channel_info(route_engine, aid)
            examples.append({
                "account_id": aid,
                "channel": ch_info["name"] if ch_info else "?",
                "error_msg": s.get("last_error_msg", "")[:120],
            })
        items.append({
            "category": "needs_human_model",
            "count": len(model_aids),
            "severity": "warning",
            "label": "🧩 模型不支持",
            "anchor": "accounts-meta",
            "examples": examples,
        })
        total += len(model_aids)

    # === 4. 自动冷却中 (degraded/failing, 非 needs_human) ===
    snap = cooldown_manager.snapshot()
    cooldown_aids = [aid for aid, s in snap.items()
                     if s.get("in_cooldown") and not s.get("needs_human")
                     and not s.get("manual_disabled")]
    if cooldown_aids:
        cooldown_examples = []
        for aid in sorted(cooldown_aids, key=lambda a: snap[a].get("remaining_seconds", 0), reverse=True)[:5]:
            s = snap[aid]
            ch_info = _lookup_channel_info(route_engine, aid)
            err_type = s.get("last_error_type", "")
            remaining = s.get("remaining_seconds", 0)
            msg = s.get("last_error_msg", "")[:100]
            label = f"{err_type} ({remaining:.0f}s)" if err_type else f"冷却中 ({remaining:.0f}s)"
            cooldown_examples.append({
                "account_id": aid,
                "channel": ch_info["name"] if ch_info else "?",
                "account_name": ch_info.get("account_name", "") if ch_info else "",
                "error_msg": f"{label} — {msg}" if msg else label,
            })
        if not exclude_transient:
            items.append({
                "category": "cooldown_degraded",
                "count": len(cooldown_aids),
                "severity": "warning",
                "label": "⚠️ 自动冷却中",
                "anchor": "accounts-meta",
                "examples": cooldown_examples,
            })
            total += len(cooldown_aids)
        # V6.3.1: 抓现场 — 无论 badge 是否排除瞬时项, 都落事件流水
        await _record_cooldown_events(session, snap, cooldown_aids)

    # === 4.5 配额桶隔离中 (V6.17) ===
    # 上游订阅窗口耗尽 (minimax Token Plan 2056) 走模型桶隔离 — 账号级不冷却,
    # 所以不落在上面任何类目, 待处理栏看不见 (A 把 2056 改判配额耗尽后新增
    # 的状态)。桶由 V6.15 恢复探测在窗口刷新后自动放行, 这里给出可见条目 +
    # 手动确认恢复入口。needs_human 账号已由 §1 的余额不足类目呈现, 不重复。
    bucket_aids = [aid for aid, s in snap.items()
                   if s.get("quarantine_models") and not s.get("manual_disabled")
                   and not s.get("needs_human")]
    if bucket_aids and not exclude_transient:
        bucket_examples = []
        for aid in sorted(bucket_aids,
                          key=lambda a: max(snap[a]["quarantine_models"].values()),
                          reverse=True)[:5]:
            s = snap[aid]
            ch_info = _lookup_channel_info(route_engine, aid)
            models = ", ".join(
                f"{m}({rem:.0f}s)" for m, rem in s["quarantine_models"].items()
            )
            # V6.22: last_error_msg 是账号级字段, 可能属于另一个模型的桶
            # (生产实证: glm-5.4 的 5h 窗口消息混进 glm-5.3/flash 的隔离告警行,
            # 看起来"重置点已过 20h 还不恢复", 实为别桶消息)。归属校验后才展示。
            msg = s.get("last_error_msg", "")[:100]
            if s.get("last_error_model") and \
                    s["last_error_model"] not in s["quarantine_models"]:
                msg = ""
            # V6.22: 钉桶 (>7d = 超过解析上限 7d 的隔离只可能是 V6.21 钉桶)
            # 显式标注停探等人工, 区别于会自动恢复的普通有界隔离
            max_rem = max(s["quarantine_models"].values(), default=0)
            pinned_hint = (
                "（已停探, 需人工确认恢复）" if max_rem > 7 * 86400 + 3600 else ""
            )
            bucket_examples.append({
                "account_id": aid,
                "channel": ch_info["name"] if ch_info else "?",
                "account_name": ch_info.get("account_name", "") if ch_info else "",
                "error_msg": (
                    f"配额桶隔离中 {models}{pinned_hint}"
                    + (f" — {msg}" if msg else "")
                ),
            })
        items.append({
            "category": "quota_bucket",
            "count": len(bucket_aids),
            "severity": "warning",
            "label": "⏳ 配额桶隔离中",
            "anchor": "accounts-meta",
            "examples": bucket_examples,
        })
        total += len(bucket_aids)

    # === 5. 人工禁用 ===
    manual_aids = [aid for aid, s in snap.items()
                   if s.get("manual_disabled")]
    if manual_aids:
        # V6.14: DB 禁用账号不在 _channels_cache (只装 active), 反查不到 →
        # 落 DB 补名, 否则示例行显示 "#11 ?" 丢渠道/账号名 (taotoken_01 实证)
        cache_miss = [aid for aid in manual_aids
                      if _lookup_channel_info(route_engine, aid) is None]
        db_names: dict[int, tuple[str, str]] = {}
        if cache_miss:
            try:
                pairs = await crud.list_accounts(session)
                db_names = {a.id: (ch.name, a.account_name) for a, ch in pairs}
            except Exception as e:
                logger.warning("待处理人工禁用示例 DB 补名失败 (非致命): %s", e)
        manual_examples = []
        for aid in manual_aids[:3]:
            s = snap[aid]
            ch_info = _lookup_channel_info(route_engine, aid)
            if ch_info:
                ch_name, acct_name = ch_info["name"], ch_info.get("account_name", "")
            else:
                ch_name, acct_name = db_names.get(aid, ("?", ""))
            manual_examples.append({
                "account_id": aid,
                "channel": ch_name,
                "account_name": acct_name,
                "error_msg": "人工禁用",
            })
        items.append({
            "category": "manual_disabled",
            "count": len(manual_aids),
            "severity": "info",
            "label": "🚫 人工禁用",
            "anchor": "accounts-meta",
            "examples": manual_examples,
        })
        total += len(manual_aids)

    return {"total": total, "items": items}


@router.get("/api/cooldown/needs-human")
async def list_needs_human():
    """V4.9: 列出所有 needs_human=True 的 account (弹窗详细列表用)"""
    from gateway.cooldown import cooldown_manager
    from gateway.router import route_engine

    snap = cooldown_manager.snapshot()
    result = []
    for aid, s in snap.items():
        if not s.get("needs_human"):
            continue
        ch_info = _lookup_channel_info(route_engine, aid)
        result.append({
            "account_id": aid,
            "channel_name": ch_info["name"] if ch_info else "?",
            "account_name": ch_info.get("account_name", "") if ch_info else "",
            "provider": ch_info.get("provider", "") if ch_info else "",
            "last_error_type": s.get("last_error_type"),
            "last_error_code": s.get("last_error_code"),
            "last_error_msg": s.get("last_error_msg"),
            "first_failure_at": s.get("first_failure_at"),
            "count": s.get("count"),
            "manual_disabled": s.get("manual_disabled"),
        })
    return {"count": len(result), "items": result}


@router.post("/api/cooldown/{account_id}/ack-recover")
async def ack_recover(account_id: int, note: str = ""):
    """V4.9: 人工确认账号问题已解决 → mark_success + 立即探活

    Body: {"note": "可选备注"}

    V6.17 (2026-10-21): mark_success 改 force=True 越过迟到成功护栏.
    此前对账号级冷却中的账号 (rate_limited 退避 / auth 24h 冷却) 点
    "确认恢复"会被 early-return 什么都不清, 按钮形同虚设; 用户已核实
    上游恢复是强信号, 应当立即放行 + 立即探活验证, 撞了再冷可接受.
    """
    from gateway.cooldown import cooldown_manager
    from db.engine import async_session_factory
    from db.models import Account
    from datetime import datetime
    from sqlalchemy import update

    cooldown_manager.mark_success(account_id, force=True)
    # 更新 DB: last_error_at 清掉
    async with async_session_factory() as session:
        await session.execute(
            update(Account)
            .where(Account.id == account_id)
            .values(last_error_at=None, last_error_type=None)
        )
        await session.commit()

    # 立即触发一次探活 (异步, 不阻塞响应)
    asyncio.create_task(_probe_one_now(account_id))

    return {"status": "ok", "account_id": account_id, "note": note}


@router.post("/api/accounts/{account_id}/manual-disable")
async def manual_disable_account(account_id: int):
    """V4.9: 人工禁用 account (路由永久排除)"""
    from gateway.cooldown import cooldown_manager
    from db.engine import async_session_factory
    from db.models import Account
    from datetime import datetime
    from sqlalchemy import update

    cooldown_manager.mark_manual_disabled(account_id)
    async with async_session_factory() as session:
        await session.execute(
            update(Account)
            .where(Account.id == account_id)
            .values(status="manual_disabled", manual_disabled_at=datetime.now())
        )
        await session.commit()
    # V6.14: 与 /enable /disable 对齐 — 立即重建路由缓存把账号移出候选
    # (排除主要靠远期 cooldown + DB status 过滤, 这里消灭最长 60s 的缓存窗口;
    #  refresh 里的对账兜底会让 DB 永远赢)
    try:
        from gateway.router import route_engine
        await route_engine.refresh_cache()
    except Exception as e:
        logger.warning("账号 %s 人工禁用后刷新路由缓存失败: %s", account_id, e)
    return {"status": "ok", "account_id": account_id}


@router.post("/api/accounts/{account_id}/manual-enable")
async def manual_enable_account(account_id: int):
    """V4.9: 解除人工禁用"""
    from gateway.cooldown import cooldown_manager
    from db.engine import async_session_factory
    from db.models import Account
    from sqlalchemy import update

    cooldown_manager.clear_manual_disabled(account_id)
    async with async_session_factory() as session:
        await session.execute(
            update(Account)
            .where(Account.id == account_id)
            .values(status="active", manual_disabled_at=None)
        )
        await session.commit()
    # V6.14: 与 /enable 对齐 — 立即重建路由缓存让账号回到候选 (此前最长 60s
    # 缓存窗口内不可路由; clear_manual_disabled 已同时清远期 cooldown)
    try:
        from gateway.router import route_engine
        await route_engine.refresh_cache()
    except Exception as e:
        logger.warning("账号 %s 解除禁用后刷新路由缓存失败: %s", account_id, e)
    return {"status": "ok", "account_id": account_id}


@router.get("/api/accounts")
async def list_accounts(
    provider: Optional[str] = Query(None, description="过滤 provider, e.g. deepseek"),
    status: Optional[str] = Query(None, description="过滤 status, e.g. active"),
    session: AsyncSession = Depends(get_session),
):
    """V4.6: 列出账号 (脱敏), 供 Dashboard 账号管理页.

    与 scripts/list_accounts.py 一致: 走 crud.list_accounts, 默认按 id 排序.
    """
    rows = await crud.list_accounts(session, provider=provider, status=status)
    return {
        "count": len(rows),
        "accounts": [_account_to_dict(acc, ch) for acc, ch in rows],
    }


@router.post("/api/accounts")
async def create_account_dashboard(
    payload: dict,
    session: AsyncSession = Depends(get_session),
):
    """V4.6: Dashboard 加账号 (等价 scripts/add_account.py).

    body:
    {
        "provider": "deepseek",       # 必填, active channel
        "name": "deepseek_02",        # 必填, 同 channel 下唯一
        "api_key": "sk-xxx",          # 必填, 不写明文字段, 直接 encrypt 入 ciphertext
        "quota_total": 100000,        # 可选
        "expires_at": "2026-11-08",   # 可选, ISO date 或 datetime
        "notes": "新用户优惠"          # 可选 (V4.5 fix: accounts.notes 列)
    }

    返回:
    - 201: { status: created, account: {...} }
    - 400: 字段缺失 / 类型错
    - 404: provider 无 active channel
    - 409: 同 channel 下 name 重复
    """
    from config import settings
    from security.crypto import encrypt

    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="payload must be dict")

    provider = payload.get("provider")
    name = payload.get("name")
    api_key = payload.get("api_key")
    quota_total = payload.get("quota_total")
    expires_at_raw = payload.get("expires_at")
    notes = payload.get("notes")

    if not provider or not isinstance(provider, str):
        raise HTTPException(status_code=400, detail="provider required (string)")
    if not name or not isinstance(name, str):
        raise HTTPException(status_code=400, detail="name required (string)")
    if not api_key or not isinstance(api_key, str):
        raise HTTPException(status_code=400, detail="api_key required (string)")
    if not settings.aimc_master_key:
        raise HTTPException(status_code=500, detail="AIMC_MASTER_KEY 未配置, 无法加密 API key")
    if quota_total is not None and not isinstance(quota_total, int):
        raise HTTPException(status_code=400, detail="quota_total must be int or null")

    expires_at = _parse_iso_datetime(expires_at_raw)

    # 1) 找 active channel
    channel = (await session.execute(
        select(Channel).where(Channel.provider == provider, Channel.status == "active").order_by(Channel.id)
    )).scalars().first()
    if not channel:
        raise HTTPException(
            status_code=404,
            detail=f"未找到 active channel: {provider} — 请先在渠道状态页添加或激活",
        )

    # 2) 重名检查
    existing = await crud.list_accounts(session, provider=provider)
    if any(acc.account_name == name for acc, _ in existing):
        raise HTTPException(status_code=409, detail=f"账号已存在: {name} (provider={provider})")

    # 3) 加密入库
    account = await crud.create_account(
        session,
        channel_id=channel.id,
        account_name=name,
        api_key="",
        api_key_ciphertext=encrypt(api_key, settings.aimc_master_key),
        status="active",
        quota_total=quota_total,
        quota_used=0,
        last_rotated_at=datetime.now(),
        expires_at=expires_at,
        notes=notes,
    )
    await session.commit()

    # 4) 路由缓存即刻刷新, 新账号下一请求可命中
    try:
        from gateway.router import route_engine
        await route_engine.refresh_cache()
    except Exception as e:
        logger.warning("账号新增后刷新路由缓存失败: id=%s err=%s", account.id, e)

    logger.info("V4.6 dashboard add: id=%s provider=%s name=%s", account.id, provider, name)
    return {
        "status": "created",
        "account": _account_to_dict(account, channel),
        "note": "下次路由生效已触发 refresh_cache",
    }


@router.post("/api/accounts/{account_id}/enable")
async def enable_account(account_id: int, session: AsyncSession = Depends(get_session)):
    """V4.6: 启用账号 (等价 rotate_account.py enable --id)."""
    return await _set_account_status(session, account_id, "active")


@router.post("/api/accounts/{account_id}/disable")
async def disable_account(account_id: int, session: AsyncSession = Depends(get_session)):
    """V4.6: 禁用账号 (等价 rotate_account.py disable --id). 软删, 不物理删除."""
    return await _set_account_status(session, account_id, "disabled")


@router.post("/api/accounts/{account_id}/rotate")
async def rotate_account_dashboard(
    account_id: int,
    payload: dict,
    session: AsyncSession = Depends(get_session),
):
    """V4.6: 轮换 key (等价 rotate_account.py rotate --id --new-key).

    body: { "api_key": "<new-api-key>" }

    返回 200/400/404, 同 create.
    """
    from config import settings
    from security.crypto import encrypt

    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="payload must be dict")
    api_key = payload.get("api_key")
    if not api_key or not isinstance(api_key, str):
        raise HTTPException(status_code=400, detail="api_key required (string)")
    if not settings.aimc_master_key:
        raise HTTPException(status_code=500, detail="AIMC_MASTER_KEY 未配置, 无法加密 API key")

    account = await crud.rotate_account_key(
        session, account_id, encrypt(api_key, settings.aimc_master_key)
    )
    if not account:
        raise HTTPException(status_code=404, detail=f"账号不存在: {account_id}")
    await session.commit()

    try:
        from gateway.router import route_engine
        await route_engine.refresh_cache()
    except Exception as e:
        logger.warning("账号 %s 轮换后刷新路由缓存失败: %s", account_id, e)

    channel = await session.get(Channel, account.channel_id)
    logger.info("V4.6 dashboard rotate: id=%s provider=%s", account_id, channel.provider if channel else "?")
    return {
        "status": "rotated",
        "account": _account_to_dict(account, channel) if channel else _account_to_dict(account, Channel()),
        "note": "下次路由生效已触发 refresh_cache",
    }


@router.post("/api/accounts/expire-check")
async def expire_check_dashboard():
    """V4.6: 扫过期 (等价 rotate_account.py expire-check / scripts/expire_accounts.py).

    返回: { status: ok, expired_count: N }
    """
    from scripts.expire_accounts import expire_accounts
    try:
        count = await expire_accounts()
    except Exception as e:
        logger.error("V4.6 expire-check 失败: %s", e)
        raise HTTPException(status_code=500, detail=f"expire-check failed: {e}")
    if count > 0:
        try:
            from gateway.router import route_engine
            await route_engine.refresh_cache()
        except Exception as e:
            logger.warning("expire-check 后刷新路由缓存失败: %s", e)
    logger.info("V4.6 dashboard expire-check: %d 个账号标记 expired", count)
    return {"status": "ok", "expired_count": count}


@router.get("/api/cooldown-events")
async def list_cooldown_events(
    hours: int = Query(24, ge=1, le=168, description="最近 N 小时"),
    limit: int = Query(100, ge=1, le=500, description="最多返回条数"),
    account_id: Optional[int] = Query(None, description="按账号过滤"),
    session: AsyncSession = Depends(get_session),
):
    """V6.3.1: 列出最近观察到的瞬时冷却事件 (运维页历史卡用)

    数据来源: /api/pending-summary 观察到非零瞬时冷却时落库的 cooldown_events
    (badge 是否 exclude_transient 都会落库)。同一 episode 只有一条 —
    cooldown_until 是去重键。
    """
    cutoff = datetime.now() - timedelta(hours=hours)
    result = await session.execute(
        select(CooldownEvent)
        .where(CooldownEvent.created_at >= cutoff,
               CooldownEvent.account_id == account_id)
        .order_by(CooldownEvent.created_at.desc())
        .limit(limit)
    ) if account_id is not None else await session.execute(
        select(CooldownEvent)
        .where(CooldownEvent.created_at >= cutoff)
        .order_by(CooldownEvent.created_at.desc())
        .limit(limit)
    )
    rows = result.scalars().all()
    return {
        "total": len(rows),
        "events": [{
            "id": r.id,
            "account_id": r.account_id,
            "channel_name": r.channel_name,
            "account_name": r.account_name,
            "error_type": r.error_type,
            "error_code": r.error_code,
            "error_msg": r.error_msg,
            "cooldown_until": r.cooldown_until,
            "remaining_seconds": r.remaining_seconds,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        } for r in rows],
    }
