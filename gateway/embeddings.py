"""Embeddings / Rerank 直通端点

背景: siliconflow 渠道的 embedding/rerank 专用模型 (BAAI/bge-m3,
Qwen/Qwen3-Embedding 等) 不进组路由 (非对话格式, 组比价无意义),
forward_request 又硬编码 /chat/completions 无法复用, 所以提供独立直通:

- POST /v1/embeddings → {sf_base}/embeddings   (OpenAI 兼容)
- POST /v1/rerank     → {sf_base}/rerank       (Jina 兼容)

设计:
- 多 provider 直通 (siliconflow / modelscope_embed 等, 按渠道 provider 识别),
  单账号直连, 不做组 failover
- 上游模型名从 model_registry.raw_ids[provider] 反查; 多 provider 并存时
  取当前可用渠道里 priority 最高者 (同 priority 按 raw_ids 声明顺序)
- 用量/费用照常入 usage_logs (复用 proxy._write_usage_log / _estimate_cost)
- 出站 URL 校验: 仅 http/https, 拒绝 localhost/环回/私有/保留地址
- 鉴权由 middleware 继承 (api_key 必带, caller_id/caller_key_id 自动透传)
"""

import asyncio
import ipaddress
import json
import logging
import time
from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from config import settings
from gateway.proxy import (
    _estimate_cost,
    _estimate_list_cost,
    _log_task_result,
    _resolve_effective_base_url,
    _write_usage_log,
)
from gateway.router import route_engine

logger = logging.getLogger(__name__)

router = APIRouter()

# 529: MiniMax 非标"服务过载"码 (V6.17d) — 与 503 同语义参与 failover
_RETRYABLE_STATUS = (429, 500, 502, 503, 504, 529)


def _error(message: str, status: int, err_type: str = "invalid_request_error",
           code: Optional[str] = None) -> JSONResponse:
    content = {"error": {"message": message, "type": err_type}}
    if code:
        content["error"]["code"] = code
    return JSONResponse(status_code=status, content=content)


def _validate_upstream_url(url: str) -> bool:
    """出站 URL 校验: 仅 http/https; 拒绝 localhost/环回/私有/保留地址"""
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False
    if host == "localhost" or host.endswith(".localhost") or host == "0.0.0.0":
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True  # 普通域名
    return not (
        ip.is_loopback or ip.is_private or ip.is_reserved
        or ip.is_link_local or ip.is_multicast or ip.is_unspecified
    )


def _available_channels() -> list[dict]:
    """从路由缓存筛选可用的渠道条目, 按 priority 降序 (同 priority 保持缓存顺序)

    provider 不可写死: embeddings/rerank 可走 siliconflow 或自建/魔搭部署
    (如 modelscope_embed), 由渠道表 provider 字段区分.
    """
    from gateway.cooldown import cooldown_manager

    channels = []
    for ch in route_engine._channels_cache:
        if not ch.get("api_key"):
            continue
        if cooldown_manager.is_in_cooldown(ch["account_id"]) \
                or cooldown_manager.is_manual_disabled(ch["account_id"]):
            continue
        channels.append(ch)
    channels.sort(key=lambda c: -(c.get("priority") or 0))
    return channels


def _pick_provider_channel(provider: str,
                           channels: Optional[list[dict]] = None) -> Optional[dict]:
    """从可用渠道里选指定 provider 的一个账号 (最高优先级)"""
    channels = channels if channels is not None else _available_channels()
    for ch in channels:
        if ch.get("provider") == provider:
            return ch
    return None


def _resolve_raw_ids(model: str) -> dict:
    """规范名 → {provider: upstream_name} (model_registry.raw_ids 反查)

    registry cache 存 active ModelRegistry ORM 对象, raw_ids 形如
    {"siliconflow": "BAAI/bge-m3", "modelscope_embed": "Qwen/..."}
    (key 是 provider 名).
    """
    reg = route_engine._registry_cache.get(model)
    if reg is None:
        return {}
    raw = reg.raw_ids
    # raw_ids 是 TEXT 列, SQLAlchemy 不解析, ORM 返回 JSON 字符串
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            raw = {}
    return raw if isinstance(raw, dict) else {}


def _resolve_upstream_name(model: str, provider: str) -> Optional[str]:
    """网关规范名 → 指定 provider 的上游原始名 (raw_ids 反查)"""
    name = _resolve_raw_ids(model).get(provider)
    return name if isinstance(name, str) and name else None


def _pick_channel_and_name(model: str, channels: Optional[list[dict]] = None,
                           excluded_providers: Optional[set] = None):
    """为 model 选可用渠道并解析上游模型名

    1. 规范名解析: 遍历 registry.raw_ids 中该 model 的所有 provider,
       选有可用渠道且渠道 priority 最高者 (平手按 raw_ids 声明顺序)
    2. 原始名兜底: registry 解析失败时, 在可用渠道里找价格行 model
       精确同名的渠道 (按 priority 取第一个), 原样透传 model 名
    excluded_providers: 额度封顶需跳过的 provider 集合
    返回 (channel, upstream_name), 落空返回 (None, None)
    """
    channels = channels if channels is not None else _available_channels()
    excluded_providers = excluded_providers or set()
    raw_ids = _resolve_raw_ids(model)

    best = None  # (priority, channel, upstream_name)
    for provider, upstream_name in raw_ids.items():
        if provider in excluded_providers:
            continue
        if not isinstance(upstream_name, str) or not upstream_name:
            continue
        ch = _pick_provider_channel(provider, channels)
        if ch is None:
            continue
        prio = ch.get("priority") or 0
        if best is None or prio > best[0]:
            best = (prio, ch, upstream_name)
    if best is not None:
        return best[1], best[2]

    for ch in channels:
        if ch.get("provider") in excluded_providers:
            continue
        if any(p.get("model") == model for p in ch.get("prices", [])):
            return ch, model
    return None, None


_USAGE_CAPS_KEY = "embeddings_usage_caps"


def _window_start(window: str) -> Optional[datetime]:
    """额度统计窗口起点 (本地时间, 与全库 DATETIME 口径一致)"""
    now = datetime.now()
    if window == "daily_tokens":
        return now.replace(hour=0, minute=0, second=0, microsecond=0)
    if window == "weekly_tokens":
        monday = now - timedelta(days=now.weekday())
        return monday.replace(hour=0, minute=0, second=0, microsecond=0)
    if window == "monthly_tokens":
        return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return None


async def _load_usage_caps() -> dict:
    """读取 settings_runtime['embeddings_usage_caps'] JSON (缺省/异常 → {})

    配置形态:
        {
          "qwen3-embedding-4b": {
            "window": "daily_tokens", "limit": 5000000,
            "capped_providers": ["siliconflow"], "fallback_model": null
          },
          "qwen3-reranker-4b": {
            "window": "daily_tokens", "limit": 5000000,
            "capped_providers": ["siliconflow"],
            "fallback_model": "baai-bge-reranker-v2-m3"
          }
        }
    """
    try:
        from sqlalchemy import select
        from db.engine import async_session_factory
        from db.models import SettingsRuntime
        async with async_session_factory() as session:
            row = (await session.execute(
                select(SettingsRuntime).where(SettingsRuntime.key == _USAGE_CAPS_KEY)
            )).scalars().first()
        raw = getattr(row, "value", None)
        if not raw:
            return {}
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception as e:
        logger.warning(f"读取 embeddings_usage_caps 失败, 按未配置处理: {e}")
        return {}


async def _sum_provider_model_tokens(provider: str, model: str, since: datetime) -> int:
    """统计 provider 下某规范名模型窗口内真实 token 用量 (usage_logs SUM)"""
    raw_name = _resolve_upstream_name(model, provider)
    if not raw_name:
        return 0
    channel_ids = sorted({
        ch.get("id") for ch in route_engine._channels_cache
        if ch.get("provider") == provider and ch.get("id") is not None
    })
    if not channel_ids:
        return 0
    try:
        from sqlalchemy import func, select
        from db.engine import async_session_factory
        from db.models import UsageLog
        async with async_session_factory() as session:
            total = (await session.execute(
                select(func.coalesce(func.sum(
                    func.coalesce(UsageLog.input_tokens, 0)
                    + func.coalesce(UsageLog.output_tokens, 0)
                ), 0)).where(
                    UsageLog.created_at >= since,
                    UsageLog.channel_id.in_(channel_ids),
                    UsageLog.model == raw_name,
                )
            )).scalar()
        return int(total or 0)
    except Exception as e:
        logger.warning(f"统计 embeddings 用量失败 (provider={provider} model={model}): {e}")
        return 0


async def _exhausted_capped_providers(model: str, cap_cfg: dict) -> set:
    """返回该模型已达额度上限的 provider 集合 (未配置/异常 → 空集, fail-open)"""
    if not isinstance(cap_cfg, dict):
        return set()
    capped = cap_cfg.get("capped_providers") or []
    limit = cap_cfg.get("limit")
    if not isinstance(capped, list) or not capped:
        return set()
    if not isinstance(limit, (int, float)) or limit <= 0:
        return set()
    since = _window_start(cap_cfg.get("window") or "daily_tokens")
    if since is None:
        return set()
    exhausted = set()
    for provider in capped:
        if not isinstance(provider, str) or not provider:
            continue
        used = await _sum_provider_model_tokens(provider, model, since)
        if used >= limit:
            exhausted.add(provider)
    return exhausted


async def _prepare(model: str, _visited: Optional[set] = None):
    """解析上游名 + 选渠道. 返回 (channel, upstream_name, error_response, meta)"""
    # P0-4: 路由前 auto-refresh stale cache (与 chat 端点一致)
    await route_engine._auto_refresh_if_stale()
    channels = _available_channels()
    if not channels:
        return None, None, _error(
            "No available channel for embeddings/rerank",
            503, "service_unavailable",
        ), {}

    caps = await _load_usage_caps()
    cap_cfg = caps.get(model) if isinstance(caps, dict) else None
    cap_cfg = cap_cfg if isinstance(cap_cfg, dict) else {}
    exhausted = await _exhausted_capped_providers(model, cap_cfg)

    channel, upstream_name = _pick_channel_and_name(
        model, channels, excluded_providers=exhausted or None,
    )
    if channel is not None:
        meta = {"quota_exhausted_providers": sorted(exhausted)} if exhausted else {}
        return channel, upstream_name, None, meta

    # 原模型被额度封顶且配置了 fallback_model (rerank 跨模型降级)
    fallback_model = cap_cfg.get("fallback_model")
    visited = set(_visited or ())
    if exhausted and isinstance(fallback_model, str) and fallback_model \
            and model not in visited:
        visited.add(model)
        fb_ch, fb_name, fb_err, fb_meta = await _prepare(fallback_model, _visited=visited)
        if fb_err is None:
            meta = dict(fb_meta or {})
            meta.update({
                "fallback_from": model,
                "fallback_model": fallback_model,
                "quota_exhausted_providers": sorted(exhausted),
            })
            return fb_ch, fb_name, None, meta
        return None, None, fb_err, {}

    raw_ids = _resolve_raw_ids(model)
    known_providers = {
        ch.get("provider") for ch in route_engine._channels_cache
        if ch.get("api_key") and ch.get("provider")
    }
    candidate_providers = [p for p in raw_ids if p in known_providers]
    if exhausted and candidate_providers \
            and all(p in exhausted for p in candidate_providers):
        return None, None, _error(
            f"Daily token cap reached for model '{model}'",
            429, "insufficient_quota", code="quota_exhausted",
        ), {"quota_exhausted_providers": sorted(exhausted)}
    if candidate_providers:
        return None, None, _error(
            f"No available channel for model '{model}' (provider temporarily unavailable)",
            503, "service_unavailable",
        ), {}
    return None, None, _error(
        f"The model '{model}' does not exist", 404,
        code="model_not_found",
    ), {}


def _extract_tokens(data: dict) -> tuple:
    """从响应提取 token 数

    embeddings (OpenAI): usage.prompt_tokens / usage.completion_tokens
    rerank (Jina 兼容): usage.total_tokens / tokens / tokens.input_tokens
    多模态 (VL-Embedding/VL-Reranker): image_tokens 与 input_tokens 分列,
    合入 input_tokens 计量 —— SF pricing 页对两模型只标单一输入价
    (0.7 元/M, 2026-10-01 官方页截图实证), image 与文本同价;
    官方文档未单独定义 image token 单价, 同价合并为近似口径。
    """
    usage = data.get("usage")
    if not isinstance(usage, dict):
        usage = {}
    input_tokens = usage.get("prompt_tokens") or 0
    output_tokens = usage.get("completion_tokens") or 0
    image_tokens = usage.get("image_tokens") or 0
    if not input_tokens:
        total = usage.get("total_tokens")
        if not isinstance(total, int):
            t = data.get("tokens")
            if isinstance(t, int):
                total = t
            elif isinstance(t, dict):
                total = t.get("input_tokens") or t.get("total_tokens")
                image_tokens = image_tokens or (t.get("image_tokens") or 0)
        # siliconflow rerank (Jina 兼容): 用量在 meta.tokens.input_tokens
        if not isinstance(total, int):
            meta = data.get("meta")
            if isinstance(meta, dict) and isinstance(meta.get("tokens"), dict):
                total = meta["tokens"].get("input_tokens") or meta["tokens"].get("total_tokens")
                image_tokens = image_tokens or (meta["tokens"].get("image_tokens") or 0)
                if not image_tokens:
                    billed = meta.get("billed_units")
                    if isinstance(billed, dict):
                        image_tokens = billed.get("image_tokens") or 0
        input_tokens = total or 0
    return int((input_tokens or 0) + (image_tokens or 0)), int(output_tokens or 0)


def _schedule_sf_usage_log(channel, upstream_name, resp, latency_ms,
                           caller_id, caller_key_id) -> None:
    """fire-and-forget 用量记录 (失败不影响主流程, 与 proxy 同款)"""
    try:
        try:
            data = resp.json()
        except Exception:
            data = {}
        input_tokens, output_tokens = _extract_tokens(data)
        cost_estimate = _estimate_cost(channel, upstream_name, input_tokens, output_tokens)
        list_cost_estimate = _estimate_list_cost(upstream_name, input_tokens, output_tokens)
        loop = asyncio.get_running_loop()
        task = loop.create_task(_write_usage_log(
            channel_id=channel.get("id"),
            account_id=channel.get("account_id"),
            model=upstream_name,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            status_code=resp.status_code,
            latency_ms=latency_ms,
            caller_id=caller_id,
            caller_key_id=caller_key_id,
            cost_estimate=cost_estimate,
            list_cost_estimate=list_cost_estimate,
        ))
        task.add_done_callback(_log_task_result)
    except Exception:
        pass  # 用量记录失败不影响主流程


async def _execute(channel: dict, upstream_name: str, path: str, body_json: dict,
                   caller_id, caller_key_id):
    """转发到上游并原样返回响应"""
    channel = dict(channel)  # V4.9.7: 浅拷贝隔离 per-request 字段
    base_url = _resolve_effective_base_url(channel)
    target_url = f"{base_url.rstrip('/')}/{path}"
    if not _validate_upstream_url(target_url):
        return _error(f"Invalid upstream URL: {target_url}", 500, "api_error")

    upstream_body = dict(body_json)
    upstream_body["model"] = upstream_name

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {channel['api_key']}",
    }

    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(settings.request_timeout, connect=10.0)
        ) as client:
            resp = await client.post(target_url, headers=headers, json=upstream_body)
    except httpx.TimeoutException:
        return _error("Upstream timeout", 504, "timeout")
    except httpx.ConnectError:
        return _error("Cannot connect to upstream", 502, "api_error")
    except httpx.HTTPError as e:
        return _error(f"Upstream request failed: {e}", 502, "api_error")
    latency_ms = int((time.monotonic() - t0) * 1000)

    # V4.9 同款: 上游响应 → cooldown (单账号无 failover, 只记状态)
    from gateway.cooldown import cooldown_manager
    from gateway.error_classifier import classify
    if resp.status_code < 400:
        cooldown_manager.mark_success(channel["account_id"])
    elif resp.status_code in _RETRYABLE_STATUS:
        try:
            resp_body = resp.text
        except Exception:
            resp_body = None
        cooldown_manager.mark_failure(
            channel["account_id"], error_info=classify(resp.status_code, resp_body, None)
        )

    _schedule_sf_usage_log(channel, upstream_name, resp, latency_ms,
                           caller_id, caller_key_id)

    return Response(
        status_code=resp.status_code,
        content=resp.content,
        media_type=resp.headers.get("content-type", "application/json"),
    )


def _parse_body(request_body: bytes):
    """解析请求体, 返回 (body_json, error_response)"""
    try:
        body_json = json.loads(request_body)
    except json.JSONDecodeError:
        return None, _error("Invalid JSON body", 400)
    if not isinstance(body_json, dict):
        return None, _error("Invalid JSON body", 400)
    return body_json, None


@router.post("/v1/embeddings")
async def embeddings(request: Request):
    """OpenAI 兼容 embeddings 直通 (多 provider: siliconflow / 自建部署等)"""
    body_json, err = _parse_body(await request.body())
    if err is not None:
        return err
    model = body_json.get("model", "")
    if not model:
        return _error("model field is required", 400)
    if not body_json.get("input"):
        return _error("input field is required", 400)

    caller_id = getattr(request.state, "caller_id", None)
    caller_key_id = getattr(request.state, "caller_key_id", None)
    channel, upstream_name, err, meta = await _prepare(model)
    if err is not None:
        return err
    resp = await _execute(channel, upstream_name, "embeddings", body_json,
                          caller_id, caller_key_id)
    if meta.get("fallback_model"):
        resp.headers["X-AIMC-Fallback-Model"] = str(meta["fallback_model"])
    return resp


@router.post("/v1/rerank")
async def rerank(request: Request):
    """Jina 兼容 rerank 直通 (多 provider + 额度上限跨模型降级)"""
    body_json, err = _parse_body(await request.body())
    if err is not None:
        return err
    model = body_json.get("model", "")
    if not model:
        return _error("model field is required", 400)
    documents = body_json.get("documents")
    if not body_json.get("query") or not isinstance(documents, list) or not documents:
        return _error("query and non-empty documents are required", 400)

    caller_id = getattr(request.state, "caller_id", None)
    caller_key_id = getattr(request.state, "caller_key_id", None)
    channel, upstream_name, err, meta = await _prepare(model)
    if err is not None:
        return err
    resp = await _execute(channel, upstream_name, "rerank", body_json,
                          caller_id, caller_key_id)
    if meta.get("fallback_model"):
        resp.headers["X-AIMC-Fallback-Model"] = str(meta["fallback_model"])
    return resp
