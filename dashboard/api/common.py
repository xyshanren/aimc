"""Dashboard API 共享 helpers / 常量 (C1 2027-01-01 拆分自 dashboard/routes.py)"""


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


STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


REPORTS_DIR = Path(__file__).resolve().parent.parent.parent / "reports"


_TRANSCRIPT_CLIP = 256 * 1024


ALLOWED_RUNTIME_KEYS = {
    "alert_channel",
    "bark_key",
    "bark_server",
    "serverchan_key",
    "feishu_webhook_url",
    "price_alert_threshold",  # Phase 4 E2: 价格波动告警阈值 (百分比字符串)
    "router_score_weights",   # P0-7: router score 5 维权重 (JSON)
}


_LOGIN_FAILS: dict[str, list[float]] = {}


_LOGIN_HTML_FALLBACK = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>AIMC Dashboard Login</title>
<style>
body { font-family: system-ui; max-width: 400px; margin: 80px auto; padding: 20px; }
input { width: 100%; padding: 10px; margin: 8px 0; box-sizing: border-box; font-size: 14px; }
button { width: 100%; padding: 10px; background: #1f6feb; color: white; border: none; cursor: pointer; font-size: 14px; }
button:hover { background: #1858bf; }
.err { color: #d73a49; margin-top: 10px; font-size: 13px; }
.hint { color: #6a737d; font-size: 12px; margin-top: 16px; }
</style></head>
<body>
<h2 style="margin-top:0;">AIMC Dashboard</h2>
<p>Enter your dashboard token to continue.</p>
<input id="t" type="password" placeholder="Dashboard token" autofocus>
<button onclick="submit()">Login</button>
<div id="err" class="err"></div>
<div class="hint">Token 来源: AIMC_DASHBOARD_TOKEN 环境变量 / .env</div>
<script>
// V6.1 安全修复: next 白名单 — 仅站内绝对路径 (拒 //外链/引号/反斜杠/尖括号),
// 与后端此前的 _safe_next_path 规则一致; 不合法回默认 /dashboard
function safeNext() {
  let n = new URLSearchParams(location.search).get('next') || '/dashboard';
  if (!n.startsWith('/') || n.startsWith('//') || n.startsWith('/\\\\')) return '/dashboard';
  if (['"', "'", '<', '>', '\\\\'].some(c => n.includes(c))) return '/dashboard';
  return n;
}
async function submit() {
  const token = document.getElementById('t').value.trim();
  if (!token) { document.getElementById('err').innerText = 'Token required'; return; }
  // 验证 + 存 cookie (HttpOnly)
  const resp = await fetch('/dashboard/api/auth/login', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ token })
  });
  if (resp.ok) {
    localStorage.setItem('aimc_dashboard_token', token);
    location.href = safeNext();
  } else {
    document.getElementById('err').innerText = 'Invalid token';
    localStorage.removeItem('aimc_dashboard_token');
  }
}
document.getElementById('t').addEventListener('keypress', e => { if (e.key === 'Enter') submit(); });
</script>
</body></html>
"""


_LOGIN_FAIL_WINDOW = 300          # 5 分钟窗口


_LOGIN_FAIL_MAX = 5               # 最多允许 5 次错误


_LOGIN_FAIL_LOCKOUT_SEC = 300     # 超出后锁定 5 分钟


def _safe_json_list(raw) -> Optional[list]:
    """registry capabilities 序列化辅助 (V6.23c, 2026-12-05).

    生产实证: glm-5.4 capabilities 曾存成裸标识符 [reasoning,...] (手工 SQL
    转义失误), 前端 JSON.parse 整卡「渲染失败」。后端统一 json.loads:
    合法 JSON 字符串 → list; 已是 list → 原样; 坏值/None → None (前端显示空,
    不炸整卡)。与 gateway/group_rules.parse_capabilities 的容错口径一致。
    """
    if raw is None:
        return None
    if isinstance(raw, (list, tuple)):
        return list(raw)
    if not isinstance(raw, str):
        return None
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else None
    except (ValueError, TypeError):
        return None


def _list_weekly_reports() -> list[dict]:
    """列出 reports/ 下所有 weekly_YYYY-MM-DD.md, 按日期倒序。"""
    if not REPORTS_DIR.exists():
        return []
    out: list[dict] = []
    for path in REPORTS_DIR.glob("weekly_*.md"):
        try:
            stat = path.stat()
            out.append({
                "filename": path.name,
                "date": path.stem.replace("weekly_", ""),
                "size_bytes": stat.st_size,
                "modified_at": stat.st_mtime,
            })
        except OSError:
            continue
    out.sort(key=lambda r: r["date"], reverse=True)
    return out


def _nearest_rank_percentile(values: list, ratio: float) -> float:
    """Python 侧 percentile (SQLite 无 percentile 聚合) — nearest-rank。

    同 scripts/aggregate_weekly_feedback.py 口径 (p50/p95 沉淀 feedback_summary).
    """
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = int(len(ordered) * ratio)
    return float(ordered[min(idx, len(ordered) - 1)])


def _resolve_key_label_map(key_rows) -> dict:
    """key 显示名消歧 (复用于 by-user / perf / user-trend)。

    key_rows: 每行含 .key_id (None=legacy) / .label / .username (key 所属用户)
    同名 label 跨用户时返回 f"{label} ({username})", key_id=None → "(legacy/env)"。
    """
    label_owners: dict[str, set] = {}
    for r in key_rows:
        if r.label and r.username:
            label_owners.setdefault(r.label, set()).add(r.username)
    out: dict = {None: "(legacy/env)"}
    for r in key_rows:
        if r.key_id is None or r.key_id in out:
            continue
        lbl = r.label or "(无标签)"
        if r.label and r.username and len(label_owners.get(r.label, set())) > 1:
            lbl = f"{r.label} ({r.username})"
        out[r.key_id] = lbl
    return out


def _cost_audit_row_dict(row, cost_yuan_priced: float) -> dict:
    """聚合行 → 响应 dict (统一字段与精度)"""
    list_cost = float(row.list_cost_yuan or 0)
    return {
        "request_count": int(row.request_count),
        "input_tokens": int(row.input_tokens or 0),
        "output_tokens": int(row.output_tokens or 0),
        "cost_yuan": round(float(row.cost_yuan or 0), 4),
        "list_cost_yuan": round(list_cost, 4),
        "saved_yuan": round(list_cost - cost_yuan_priced, 4),
        "list_known_requests": int(row.list_known_requests or 0),
    }


def _cost_audit_totals(items: list[dict]) -> dict:
    """items 汇总 + 标价覆盖率"""
    total_req = sum(i["request_count"] for i in items)
    known = sum(i["list_known_requests"] for i in items)
    return {
        "request_count": total_req,
        "cost_yuan": round(sum(i["cost_yuan"] for i in items), 4),
        "list_cost_yuan": round(sum(i["list_cost_yuan"] for i in items), 4),
        "saved_yuan": round(sum(i["saved_yuan"] for i in items), 4),
        "list_known_requests": known,
        "list_coverage_pct": round(known / total_req * 100, 1) if total_req else 0.0,
    }


def _build_cache_price_maps(price_rows) -> tuple[dict, dict]:
    """V6.13: 从 price_snapshots 行构建缓存价查找表 (按渠道×模型 + 模型兜底)。

    返回 (by_ch_model, by_model), 值形如 {"input": float|None, "cached": float|None}。

    取价规则 (与 gateway.proxy._estimate_cost 计费口径对齐):
    - 价格存在 normal/peak/cache_hit 等多种 price_type 行里, 缓存价在
      cached_input_price 列 (生产实测 149 行 normal 中 78 行有值; 无 cache_hit 行)
    - 同一键多行时以 effective_from 最新且该字段非空者为准 (调用方已按
      effective_from 升序传入 → 非空值后写覆盖前写)
    """
    by_ch_model: dict = {}
    by_model: dict = {}

    def _fill(target: dict, key, row) -> None:
        slot = target.setdefault(key, {"input": None, "cached": None})
        if row.input_price is not None:
            slot["input"] = float(row.input_price)
        if row.cached_input_price is not None:
            slot["cached"] = float(row.cached_input_price)

    for r in price_rows:
        _fill(by_ch_model, (r.channel_id, r.model), r)
        _fill(by_model, r.model, r)
    return by_ch_model, by_model


def _cache_saved_yuan(ch_model_prices: dict, model_prices: dict,
                      channel_id, model: str, cached_t: int) -> tuple[float, bool]:
    """V6.13: 缓存节省 (元) — 计费一致口径。

    节省 = 命中 token × (input_price − cached_input_price) / 1e6,
    与 gateway.proxy._estimate_cost 的计费公式互为镜像:
    - 有 cached_input_price → 命中部分按 cached 价计费, 差额即节省
    - 无 cached_input_price → 计费侧按 input_price 兜底 (无优惠) → 节省 0
      (V6.13 前此处用其他渠道/模型的均价 ×9 估算, 会把免费/按次计费渠道的
       命中 token 按付费渠道单价计价, 严重高估)

    返回 (saved_yuan, priced) — priced=False 表示该 (渠道,模型) 无可用缓存价,
    其命中 token 计入"未覆盖", 供前端提示口径可信度。
    """
    if cached_t <= 0:
        return 0.0, True
    slot = ch_model_prices.get((channel_id, model)) or {}
    cached_price = slot.get("cached")
    input_price = slot.get("input")
    if cached_price is None:
        # 该渠道无缓存价 (或无该模型价格行): 保守判为无节省, 不做跨渠道外推
        return 0.0, False
    if input_price is None:
        # 有缓存价但无常规输入价 → 无法算差额, 按 cache 10% 惯例保守估差额
        input_price = cached_price * 10
    diff = max(input_price - cached_price, 0.0)
    return cached_t * diff / 1_000_000, True


async def _record_cooldown_events(session: AsyncSession, snap: dict, cooldown_aids: list) -> None:
    """V6.3.1: 瞬时冷却抓现场 — 观察 → 去重 → 落 cooldown_events 流水

    去重键: 同账号最近一条流水的 cooldown_until。CooldownManager.mark_failure
    在同一 episode 内不再失败时 cooldown_until 稳定不变 — badge 30s + ops 60s
    双观察者重复调用也只插一行; episode 内再次失败会刷新 cooldown_until,
    产生新行 (可接受: 记录了刷新这个事实)。

    失败安全: 落库出错只打日志, 不影响 pending-summary 主响应。
    """
    from gateway.router import route_engine as _route_engine
    try:
        for aid in cooldown_aids:
            s = snap[aid]
            observed_until = s.get("cooldown_until")
            if observed_until is None:
                continue
            last = (await session.execute(
                select(CooldownEvent.cooldown_until)
                .where(CooldownEvent.account_id == aid)
                .order_by(CooldownEvent.id.desc())
                .limit(1)
            )).scalar()
            if last is not None and abs(last - observed_until) < 0.001:
                continue  # 同一 episode 已记录过
            ch_info = _lookup_channel_info(_route_engine, aid)
            session.add(CooldownEvent(
                account_id=aid,
                channel_name=(ch_info or {}).get("name"),
                account_name=(ch_info or {}).get("account_name"),
                error_type=s.get("last_error_type"),
                error_code=s.get("last_error_code"),
                error_msg=(s.get("last_error_msg") or "")[:200],
                cooldown_until=observed_until,
                remaining_seconds=s.get("remaining_seconds"),
            ))
        await session.commit()
    except Exception as e:  # noqa: BLE001
        logger.warning("cooldown_events 落库失败 (不影响 pending-summary): %s", e)
        await session.rollback()


def _lookup_channel_info(route_engine, account_id: int) -> Optional[dict]:
    """通过 account_id 查 channel name + account_name"""
    for ch in route_engine._channels_cache:
        if ch.get("account_id") == account_id:
            return ch
    return None


async def _probe_one_now(account_id: int):
    """立即探活一个 account (供 ack-recover 触发)"""
    from config import settings
    from db.engine import async_session_factory
    from db.models import Account, AccountHealthLog
    from intelligence.channel_health import _probe_one
    from gateway.cooldown import cooldown_manager
    from gateway.error_classifier import ErrorCategory, ErrorInfo
    from sqlalchemy import select

    try:
        async with async_session_factory() as session:
            stmt = select(Account).where(Account.id == account_id)
            acc = (await session.execute(stmt)).scalar_one_or_none()
        if not acc:
            return

        from security.crypto import try_decrypt
        api_key = None
        try:
            if acc.api_key_ciphertext:
                api_key = try_decrypt(acc.api_key_ciphertext, settings.aimc_master_key)
        except Exception:
            pass

        from db.models import Channel
        async with async_session_factory() as session:
            ch = (await session.execute(
                select(Channel).where(Channel.id == acc.channel_id)
            )).scalar_one_or_none()
        if not ch:
            return

        base_url = (ch.api_base or ch.base_url or "").strip()
        result = await _probe_one(account_id, base_url, api_key)

        # 写日志
        async with async_session_factory() as session:
            log = AccountHealthLog(
                account_id=account_id,
                triggered_by="recovery_check",
                success=1 if result["success"] else 0,
                status_code=result.get("status_code"),
                error_type=result.get("error_type"),
                error_msg=result.get("error_msg"),
                latency_ms=result.get("latency_ms"),
            )
            session.add(log)
            await session.commit()

        # 回写 cooldown
        if result["success"]:
            cooldown_manager.probe_result(account_id, success=True)
        else:
            try:
                cat = ErrorCategory(result.get("error_type") or "unknown")
            except ValueError:
                cat = ErrorCategory.UNKNOWN
            info = ErrorInfo(
                category=cat,
                error_code=result.get("error_code"),
                error_msg=result.get("error_msg") or "",
                needs_human=cat in (ErrorCategory.QUOTA_EXHAUSTED, ErrorCategory.AUTH_FAILED,
                                     ErrorCategory.MODEL_UNSUPPORTED),
                suggested_cooldown_seconds=60,
                suggested_probe_after_seconds=300,
            )
            cooldown_manager.probe_result(account_id, success=False, error_info=info)
    except Exception as e:
        import logging as _log
        _log.getLogger(__name__).warning(f"_probe_one_now #{account_id} 失败: {e}")


def _get_client_ip(request: Request) -> str:
    """取客户端真实 IP。Cloudflare Tunnel 注入 CF-Connecting-IP 头，
    X-Forwarded-For 链里的第一个 public IP 作为 fallback。"""
    cf_ip = request.headers.get("CF-Connecting-IP", "").strip()
    if cf_ip:
        return cf_ip
    xff = request.headers.get("X-Forwarded-For", "").strip()
    if xff:
        return xff.split(",")[0].strip()
    host = getattr(request.client, "host", None) if request.client else None
    return host or "unknown"


def _mask_key_display(ciphertext: Optional[bytes]) -> str:
    """账号列表里显示的 key 状态: encrypted(hex 末尾4字节) / missing.

    为什么不解密: dashboard handler 不依赖 AIMC_MASTER_KEY, 避免路由层错误传递.
    实际明文只有加密入库路径 (scripts/add_account.py) 会写入, 无 dashboard 反向解密需求.
    """
    if not ciphertext:
        return "(未加密)"
    # 取末尾 4 字节 hex 作为弱校验标识 (同账号轮换时变化, 但不可逆推明文)
    return f"encrypted:{ciphertext[-4:].hex()}"


def _account_to_dict(account: Account, channel: Channel) -> dict:
    """账号 + channel 转 dict 给前端. key 脱敏, status 颜色由前端 style.css 控制."""
    return {
        "id": account.id,
        "channel_id": account.channel_id,
        "provider": channel.provider,
        "channel_name": channel.name,
        "account_name": account.account_name,
        "status": account.status,
        # V6.14: 暴露人工禁用时间 — 此前该列只在 DB 里, 前端/API 都看不到,
        # 「status 已 active 但 manual_disabled_at 残留」这类脱同步无从排查
        "manual_disabled_at": (
            account.manual_disabled_at.isoformat() if account.manual_disabled_at else None
        ),
        "quota_total": account.quota_total,
        "quota_used": account.quota_used or 0,
        "quota_remaining": account.quota_remaining,
        "quota_pct": (
            round(account.quota_used / account.quota_total * 100, 1)
            if account.quota_total else None
        ),
        "last_rotated_at": account.last_rotated_at.isoformat() if account.last_rotated_at else None,
        "expires_at": account.expires_at.isoformat() if account.expires_at else None,
        "notes": account.notes,
        "key_display": _mask_key_display(account.api_key_ciphertext),
        "created_at": account.created_at.isoformat() if account.created_at else None,
    }


def _parse_iso_datetime(value) -> Optional[datetime]:
    """解析 ISO 8601 datetime/date 字符串; 容错: 'YYYY-MM-DD' 也接受."""
    if not value:
        return None
    if not isinstance(value, str):
        raise HTTPException(status_code=400, detail=f"expires_at must be string, got {type(value).__name__}")
    # datetime.fromisoformat 支持 'YYYY-MM-DD' (Python 3.11+) / 'YYYY-MM-DDTHH:MM:SS'
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        # 试一下仅日期格式
        try:
            return datetime.fromisoformat(value + "T00:00:00")
        except ValueError:
            raise HTTPException(status_code=400, detail=f"expires_at format invalid: {value} (use YYYY-MM-DD or ISO)")


async def _set_account_status(session: AsyncSession, account_id: int, new_status: str) -> dict:
    """V4.6: 切换 active/disabled, 返回 dict 或抛 404."""
    account = await crud.update_account_status(session, account_id, new_status)
    if not account:
        raise HTTPException(status_code=404, detail=f"账号不存在: {account_id}")
    # V6.14: 非人工禁用态一律清 DB 时间戳, 与 /manual-enable 对齐 — 否则出现
    # status=active 但 manual_disabled_at 残留 (glm_01 生产实证的脱同步形态)
    if new_status != "manual_disabled":
        account.manual_disabled_at = None
    await session.commit()
    # V6.14: 内存冷却态与 DB 同步 — 此前本路径只写 DB, 账号表「启用」后内存
    # manual_disabled + 远期 cooldown 残留, 待处理仍显示「人工禁用」且路由
    # 继续排除 (glm_01 启用后僵死 4 天实证)。下面 refresh_cache 里另有对账
    # 兜底 (DB 永远赢), 这里显式同步是让语义不依赖 refresh 成败。
    from gateway.cooldown import cooldown_manager
    if new_status == "manual_disabled":
        cooldown_manager.mark_manual_disabled(account_id)
    else:
        cooldown_manager.clear_manual_disabled(account_id)
    # refresh 路由缓存
    try:
        from gateway.router import route_engine
        await route_engine.refresh_cache()
    except Exception as e:
        logger.warning("账号 %s 状态变更后刷新路由缓存失败: %s", account_id, e)
    channel = await session.get(Channel, account.channel_id)
    return _account_to_dict(account, channel) if channel else _account_to_dict(account, Channel())


def _api_key_to_dict(k: ApiKey) -> dict:
    """ApiKey 转脱敏 dict (永不返回 key_hash)"""
    # V6.11: allowed_groups 解析 (坏 JSON 原样透出, 写入口已校验, 正常不会发生)
    try:
        allowed_groups = json.loads(k.allowed_groups) if k.allowed_groups else None
    except (ValueError, TypeError):
        allowed_groups = k.allowed_groups
    return {
        "id": k.id,
        "key_prefix": k.key_prefix,
        "is_admin": bool(k.is_admin),
        "status": k.status,
        "label": k.label,
        "allowed_groups": allowed_groups,
        "last_used_at": k.last_used_at.isoformat() if k.last_used_at else None,
        "created_at": k.created_at.isoformat() if k.created_at else None,
    }


def _auto_join_non_t0() -> bool:
    """运行时读取 AUTO_JOIN_NON_T0 (延迟 import 避免循环依赖, 测试可 monkeypatch)"""
    from intelligence.model_sync import AUTO_JOIN_NON_T0
    return AUTO_JOIN_NON_T0


def _auto_join_min_confidence() -> float:
    """运行时读取 AUTO_JOIN_MIN_CONFIDENCE (V6.4 S3, 2026-09-11)"""
    from intelligence.model_sync import AUTO_JOIN_MIN_CONFIDENCE
    return AUTO_JOIN_MIN_CONFIDENCE
