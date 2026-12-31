"""Dashboard 用户 Key 管理端点 (C1 拆分自 dashboard/routes.py)"""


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
    _api_key_to_dict,
)


router = APIRouter()


@router.get("/api/keys")
async def list_user_keys(session: AsyncSession = Depends(get_session)):
    """V4.8: 列出所有 user + 其 api_key (脱敏, 不含 key_hash)"""
    users = (await session.execute(
        select(User).order_by(User.id)
    )).scalars().all()

    result = []
    for u in users:
        keys = (await session.execute(
            select(ApiKey).where(ApiKey.user_id == u.id).order_by(ApiKey.id)
        )).scalars().all()
        result.append({
            "id": u.id,
            "username": u.username,
            "display_name": u.display_name,
            "role": u.role,
            "status": u.status,
            "daily_token_limit": u.daily_token_limit,
            "monthly_token_limit": u.monthly_token_limit,
            "notes": u.notes,
            "keys": [_api_key_to_dict(k) for k in keys],
        })
    return {"count": len(result), "users": result}


@router.post("/api/keys/{key_id}/revoke")
async def revoke_api_key(key_id: int, session: AsyncSession = Depends(get_session)):
    """V4.8: 吊销 api_key (status active → revoked, 软删)

    幂等: 已 revoked 的 key 再调也返回 ok。
    清 middleware 的 _apikey_cache 使吊销立即生效 (否则最迟 30s)。
    """
    api_key = await session.get(ApiKey, key_id)
    if not api_key:
        raise HTTPException(status_code=404, detail=f"Key 不存在: {key_id}")

    if api_key.status != "revoked":
        api_key.status = "revoked"
        await session.commit()
        logger.info("V4.8 dashboard revoke: key_id=%s user_id=%s prefix=%s",
                     key_id, api_key.user_id, api_key.key_prefix)

        # 清 middleware 鉴权缓存, 使吊销立即生效
        try:
            import gateway.middleware as mw
            mw._apikey_cache.clear()
        except Exception as e:
            logger.warning("清 middleware _apikey_cache 失败 (非致命, 30s 后自动过期): %s", e)

    return {"status": "revoked", "key": _api_key_to_dict(api_key)}


@router.post("/api/keys", status_code=201)
async def create_user_key(payload: dict, session: AsyncSession = Depends(get_session)):
    """V6.1 (2026-09-03): 创建/复用 user + 发一把新 api_key (等价 add_user_key.py)。

    V6.1 架构友好化: 此前"发 key"只有 CLI (scripts/add_user_key.py), agent 无法
    通过 REST 完成 — 现补齐。语义与 CLI 对齐:
    - username 已存在 → 复用该 user, 只加新 key
    - username 不存在 → 新建 user (role 默认: admin=true → admin, 否则 user)
    - key 明文只在响应里出现一次, 库里只存 SHA256 hash

    body: {
        "username": "zhangsan",              # 必填
        "display_name": "张三",               # 可选
        "label": "笔记本",                    # 可选, key 标签
        "admin": false,                      # 可选, 发 admin key (可访问 dashboard 全数据)
        "daily_limit": 100000,               # 可选, 每日 token 限额 (NULL=不限)
        "monthly_limit": 1000000,            # 可选, 每月 token 限额 (NULL=不限)
        "notes": "产品组",                    # 可选, 用户备注
        "allowed_groups": ["tier:light"]     # 可选, V6.11 组白名单 (数组或逗号分隔
                                             # 字符串; NULL/空=不限; 组名须存在于 model_groups)
    }
    返回 201: { user_id, key_id, key_prefix, label, allowed_groups, key_plain }
    """
    import hashlib
    import secrets

    username = (payload.get("username") or "").strip()
    if not username:
        raise HTTPException(status_code=400, detail="username 必填")

    is_admin = bool(payload.get("admin", False))
    role = payload.get("role") or ("admin" if is_admin else "user")

    # V6.11: 组白名单归一化 + 校验 (组名必须存在于 model_groups, 防 typo 入库)
    allowed_groups = payload.get("allowed_groups")
    if allowed_groups is not None:
        if isinstance(allowed_groups, str):
            allowed_groups = [g.strip() for g in allowed_groups.split(",") if g.strip()]
        if not isinstance(allowed_groups, list) or not all(isinstance(g, str) and g for g in allowed_groups):
            raise HTTPException(status_code=400, detail="allowed_groups 须为组名字符串数组或逗号分隔字符串")
        if allowed_groups:
            existing_groups = set((await session.execute(
                select(ModelGroup.group_id)
            )).scalars().all())
            unknown = [g for g in allowed_groups if g not in existing_groups]
            if unknown:
                raise HTTPException(
                    status_code=400,
                    detail=f"未知组: {sorted(set(unknown))} (合法组: {sorted(existing_groups)})",
                )
        else:
            allowed_groups = None  # 空数组归一为不限

    # 查或建 user (与 add_user_key.py 语义一致)
    user = (await session.execute(
        select(User).where(User.username == username)
    )).scalars().first()
    if user is None:
        user = User(
            username=username,
            display_name=payload.get("display_name") or username,
            role=role,
            status="active",
            daily_token_limit=payload.get("daily_limit"),
            monthly_token_limit=payload.get("monthly_limit"),
            notes=payload.get("notes"),
        )
        session.add(user)
        await session.flush()
    elif user.status != "active":
        raise HTTPException(status_code=400, detail=f"user {username} 状态 {user.status}, 不能发 key")

    # 生成 key: 明文只返回一次, 库里只存 hash
    key_plain = "aimc-" + secrets.token_urlsafe(32)
    api_key = ApiKey(
        user_id=user.id,
        key_hash=hashlib.sha256(key_plain.encode()).hexdigest(),
        key_prefix=key_plain[:8],
        is_admin=1 if is_admin else 0,
        status="active",
        label=payload.get("label"),
        allowed_groups=json.dumps(allowed_groups) if allowed_groups else None,
    )
    session.add(api_key)
    await session.commit()
    logger.info("V6.1 dashboard create key: user_id=%s username=%s key_id=%s admin=%s allowed_groups=%s",
                user.id, username, api_key.id, is_admin, allowed_groups)

    return {
        "user_id": user.id,
        "key_id": api_key.id,
        "key_prefix": api_key.key_prefix,
        "label": api_key.label,
        "allowed_groups": allowed_groups,
        "key_plain": key_plain,
    }
