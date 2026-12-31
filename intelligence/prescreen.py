"""情报预筛 (V6.x 2026-12-31, Phase 3-1) — 页面送大模型解析前的粗筛开关 (默认关)

背景 (transcript-corpus/sensenova-decision-plan.md §2.5 B / §2.6):
- 情报解析 (intelligence.parser.parse_content) 把整段 Markdown 丢给大模型解析 JSON —
  404/导航/无关页也白烧一次解析调用。
- shadow 评估 (transcript-corpus/shadow/report_20261231.md) 显示 sensenova-decision 的
  has_intel (noul) 在阈值 0.2 时 precision 1.00、可跳过 17% (略低于 20% 升级门槛) →
  本开关默认关闭, 数据积累够了再开。

配置 (settings_runtime['intel_prescreen'], JSON 字符串):
    {"enabled": false, "threshold": 0.2, "timeout": 15, "sources": []}
  - enabled   总开关 (默认 false → 不调用决策模型, 行为与旧版完全一致)
  - threshold has_intel 概率 < threshold → 跳过解析 (宁漏勿错, 默认 0.2)
  - sources   只对指定 provider / source_type 生效 (空 = 全部)
  - timeout   决策调用超时秒数

行为:
  - 决策调用失败/超时/非 200 → fail-open (不跳过, 照常解析) + WARNING 日志
  - 跳过时返回 (True, info): healer 记日志并提交页面 hash (该页视为已处理)
  - 运行统计写 settings_runtime['intel_prescreen_stats'] (best-effort)
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime

import httpx

logger = logging.getLogger(__name__)

CONFIG_KEY = "intel_prescreen"
STATS_KEY = "intel_prescreen_stats"
DEFAULT_CONFIG = {
    "enabled": False,
    "threshold": 0.2,
    "timeout": 15,
    "sources": [],
}
_CACHE_TTL = 60.0
_cache: dict = {"ts": 0.0, "cfg": dict(DEFAULT_CONFIG)}

HAS_INTEL_QUESTION = {
    "has_intel": {
        "type": "noul",
        "instructions": "该页面是否包含对 AI 模型情报有用的信息（优惠、价格、新模型/模型元信息、benchmark）？",
        "criteria": {
            "true": "页面包含优惠/价格/模型清单/模型元信息/benchmark 等情报信息",
            "false": "页面为 404/导航/无关内容/纯宣传无实质信息",
        },
    },
}


def _normalize_cfg(raw) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if isinstance(raw, dict):
        cfg.update({k: raw[k] for k in DEFAULT_CONFIG if k in raw})
    try:
        cfg["threshold"] = float(cfg["threshold"])
    except (TypeError, ValueError):
        cfg["threshold"] = DEFAULT_CONFIG["threshold"]
    try:
        cfg["timeout"] = float(cfg["timeout"])
    except (TypeError, ValueError):
        cfg["timeout"] = DEFAULT_CONFIG["timeout"]
    cfg["enabled"] = bool(cfg["enabled"])
    src = cfg.get("sources")
    cfg["sources"] = [str(s) for s in src] if isinstance(src, list) else []
    return cfg


async def load_config(force: bool = False) -> dict:
    """读 settings_runtime['intel_prescreen'] (60s TTL 缓存); 失败回落默认关"""
    now = time.time()
    if not force and now - _cache["ts"] < _CACHE_TTL:
        return _cache["cfg"]
    try:
        from sqlalchemy import select
        from db.engine import async_session_factory
        from db.models import SettingsRuntime
        async with async_session_factory() as session:
            row = (await session.execute(
                select(SettingsRuntime.value).where(SettingsRuntime.key == CONFIG_KEY)
            )).scalar_one_or_none()
        cfg = _normalize_cfg(json.loads(row) if row else None)
    except Exception as e:  # noqa: BLE001
        logger.debug("读取 intel_prescreen 配置失败, 按默认(关)处理: %s", e)
        cfg = dict(DEFAULT_CONFIG)
    _cache["ts"] = now
    _cache["cfg"] = cfg
    return cfg


def _gateway_endpoint() -> tuple[str, str]:
    """决策端点 = 网关 /v1/systemone (与 parser._get_client 同源的两档配置)"""
    from config import settings
    if settings.openai_api_key:
        base = (settings.openai_base_url or "").rstrip("/")
        key = settings.openai_api_key
    else:
        base = f"http://127.0.0.1:{settings.port}/v1"
        key = settings.api_key or "aimc-parse-selfcall"
    return f"{base}/systemone", key


async def _post_systemone(url: str, key: str, body: dict, timeout: float):
    """POST 决策端点 (单独抽出便于测试 monkeypatch)"""
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(
            url, headers={"Authorization": f"Bearer {key}"}, json=body)
    return resp.status_code, resp.json()


def _build_state(content: str, provider: str, url: str, source_type: str) -> str:
    from intelligence.cleaner import clean_html
    cleaned = clean_html(content, max_chars=3000)
    return (f"页面来源：{provider} ({url})\n采集源类型：{source_type}\n"
            f"清洗后的 Markdown 内容：\n---\n{cleaned}\n---")


async def _update_stats(skipped: bool, prob: float | None) -> None:
    """best-effort 写运行统计 (失败忽略)"""
    try:
        from db.engine import async_session_factory
        from db.crud import get_runtime_setting, set_runtime_setting
        async with async_session_factory() as session:
            raw = await get_runtime_setting(session, STATS_KEY)
            try:
                stats = json.loads(raw) if raw else {}
            except (TypeError, ValueError):
                stats = {}
            if not isinstance(stats, dict):
                stats = {}
            stats["total"] = int(stats.get("total") or 0) + 1
            if skipped:
                stats["skipped"] = int(stats.get("skipped") or 0) + 1
            else:
                stats["kept"] = int(stats.get("kept") or 0) + 1
            stats["last_at"] = datetime.now().isoformat(timespec="seconds")
            if prob is not None:
                stats["last_prob"] = round(float(prob), 4)
            await set_runtime_setting(session, STATS_KEY,
                                      json.dumps(stats, ensure_ascii=False))
    except Exception as e:  # noqa: BLE001
        logger.debug("写 intel_prescreen_stats 失败 (非致命): %s", e)


async def prescreen(content: str, provider: str, url: str,
                    source_type: str) -> tuple[bool, dict]:
    """页面粗筛: 返回 (是否跳过解析, 诊断信息)。

    - 开关关 / 不在 sources 白名单 → (False, {}) (不调用决策模型)
    - has_intel 概率 < threshold → (True, {...})
    - 调用失败 / 超时 / 非 200 → (False, {"error": ...}) (fail-open)
    """
    cfg = await load_config()
    if not cfg["enabled"]:
        return False, {}
    sources = cfg["sources"]
    if sources and provider not in sources and source_type not in sources:
        return False, {}

    state = _build_state(content, provider, url, source_type)
    body = {
        "model": "sensenova-decision",
        "state": state,
        "questions": HAS_INTEL_QUESTION,
    }
    gw_url, gw_key = _gateway_endpoint()
    t0 = time.monotonic()
    try:
        status, data = await _post_systemone(gw_url, gw_key, body, cfg["timeout"])
    except Exception as e:  # noqa: BLE001
        logger.warning("情报预筛调用失败 (fail-open, 照常解析): %s - %s",
                       provider, e)
        return False, {"error": f"{type(e).__name__}: {e}"}
    latency_ms = int((time.monotonic() - t0) * 1000)
    if status != 200 or not isinstance(data, dict):
        logger.warning("情报预筛返回异常 (fail-open): provider=%s status=%s",
                       provider, status)
        return False, {"status": status}
    prob = ((data.get("answers") or {}).get("has_intel") or {}).get("noul")
    if not isinstance(prob, (int, float)):
        return False, {"status": status, "error": "missing answers.has_intel.noul"}
    prob = float(prob)
    skip = prob < cfg["threshold"]
    info = {
        "prob": prob,
        "threshold": cfg["threshold"],
        "skip": skip,
        "latency_ms": latency_ms,
        "usage": data.get("usage"),
    }
    await _update_stats(skip, prob)
    return skip, info
