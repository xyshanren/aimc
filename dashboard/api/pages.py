"""Dashboard 页面 / 登录鉴权 (C1 拆分自 dashboard/routes.py)"""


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
    STATIC_DIR,
    _LOGIN_FAILS,
    _LOGIN_FAIL_LOCKOUT_SEC,
    _LOGIN_FAIL_MAX,
    _LOGIN_FAIL_WINDOW,
    _LOGIN_HTML_FALLBACK,
    _get_client_ip,
)


router = APIRouter()


@router.get("", response_class=HTMLResponse)
async def dashboard_page():
    """Dashboard 主页面

    V6.10.1 (2026-09-20): 静态资源 7d 强缓存 (app.py _static_cache_headers,
    max-age=604800) 会钉住旧 app.js — index.html 每次都是新拉的 (无 Cache-Control),
    但 /static/app.js / style.css 被浏览器缓存 7 天 → 发版后用户看不到新功能
    (实证: 性能统计卡有 HTML 骨架无数据、range 选择器不跟随)。
    app.py 注释假设"文件名带内容哈希", 但前端并无构建哈希 — 这里在 serving 层
    按资源文件 mtime 注入 ?v= 版本 query 击穿缓存, 每次发版资源变更自动失效。
    """
    index_file = STATIC_DIR / "index.html"
    if index_file.exists():
        content = index_file.read_text(encoding="utf-8")
        _v = 0
        for _f in ("app.js", "style.css"):
            _p = STATIC_DIR / _f
            if _p.exists():
                _v = max(_v, int(_p.stat().st_mtime))
        if _v:
            content = content.replace(
                'src="/static/app.js"', f'src="/static/app.js?v={_v}"')
            content = content.replace(
                'href="/static/style.css"', f'href="/static/style.css?v={_v}"')
        return HTMLResponse(content=content)
    return HTMLResponse(content="<h1>AIMC Dashboard</h1><p>static/index.html not found</p>")


@router.get("/login", response_class=HTMLResponse)
async def dashboard_login_page():
    """P1-7: dashboard 登录页 (浏览器访问 /dashboard 无 token 时重定向到这里)

    显示一个简单的 token 输入框, 提交后 JS 把 token 存 localStorage,
    并跳转到 ?next= 指定的路径。
    V6.1 安全修复 (Mimosa medium): 服务端不再把 ?next= 拼进页面
    （旧写法 `location.href = '{next_path}'` 构成 服务端污点→JS 注入/开放跳转），
    改由页面 JS 从 URLSearchParams 自取 + 白名单校验 (见 safeNext)。
    """
    login_file = STATIC_DIR / "login.html"
    if login_file.exists():
        return HTMLResponse(content=login_file.read_text(encoding="utf-8"))
    # Fallback inline HTML (避免引入独立 static 文件 — 简单优先)
    return HTMLResponse(content=_LOGIN_HTML_FALLBACK)


@router.get("/api/auth/status")
async def dashboard_auth_status():
    """P1-7: dashboard 鉴权状态查询

    返回:
    - auth_enabled: bool — dashboard 是否启用鉴权 (跟 env AIMC_DASHBOARD_TOKEN 联动)
    - auth_required: bool — 当前请求是否已鉴权 (有有效 token)

    前端 JS 用这个判断:
    - auth_enabled=False → 直接显示 dashboard (legacy)
    - auth_enabled=True + auth_required=False → 跳 /dashboard/login
    - auth_enabled=True + auth_required=True → 显示 dashboard
    """
    from config import settings
    return {
        "auth_enabled": settings.dashboard_auth_enabled,
        "auth_required": False,  # middleware 已拦截未鉴权请求, 走到这里都是有 token 的
    }


@router.post("/api/auth/login")
async def dashboard_auth_login(request: Request):
    """P1-7: dashboard 登录端点 (备选 — 浏览器可用 fetch 提交而非 URL query)

    Body: {"token": "<token>"}
    Returns:
    - 200 + Set-Cookie: aimc_dashboard_token=<token>; Secure; HttpOnly; SameSite=Lax (浏览器场景)
    - 401: 错误 token
    - 429: 频繁错误尝试 (5 次/5 分钟/IP, P2 防护)
    """
    from starlette.responses import JSONResponse
    from config import settings
    import hmac, time as _time

    ip = _get_client_ip(request)
    now = _time.time()

    # 检查是否被锁定
    fails = _LOGIN_FAILS.get(ip, [])
    fails = [ts for ts in fails if now - ts < _LOGIN_FAIL_WINDOW]
    _LOGIN_FAILS[ip] = fails
    if len(fails) >= _LOGIN_FAIL_MAX:
        return JSONResponse(
            status_code=429,
            content={"error": {
                "message": f"Too many login attempts. Retry after {_LOGIN_FAIL_LOCKOUT_SEC}s.",
                "type": "rate_limit_error",
            }},
        )

    body = await request.json()
    provided = body.get("token", "").strip()
    if not hmac.compare_digest(provided, settings.dashboard_token):
        fails.append(now)
        _LOGIN_FAILS[ip] = fails
        return JSONResponse(
            status_code=401,
            content={"error": {"message": "Invalid token", "type": "authentication_error"}},
        )
    # 登录成功 — 清除该 IP 的失败记录
    _LOGIN_FAILS.pop(ip, None)
    # 设 cookie (浏览器场景)
    response = JSONResponse(content={"ok": True})
    response.set_cookie(
        key="aimc_dashboard_token",
        value=provided,
        httponly=True,
        samesite="lax",
        secure=True,               # P2: 仅 HTTPS 下发送 (Cloudflare Tunnel 提供 TLS)
        max_age=86400 * 7,         # 7 天
    )
    return response
