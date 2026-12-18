"""上游直调 helper (V6.24, 2026-12-06) — 从静态评测 runner 迁出

Agent 边界评测 (agent_runner) 需要"锁渠道直调上游"的 HTTP 能力, 原实现在
evaluation/runner.py (静态题库评测模块, 已下线)。迁到这里独立为 upstream,
供 agent_runner 复用, 语义与评测 runner 一致 (不经网关回环, 不写 usage_logs)。

_validate_target: 出站护栏 (仅 http/https, 拒 localhost/私有/保留地址)。
_call_upstream:   POST /chat/completions, 返回 (json_response | None, err | None)。
"""

from __future__ import annotations

import logging
from typing import Optional

import httpx

logger = logging.getLogger(__name__)


def _validate_target(base_url: str) -> bool:
    """出站护栏: 仅 http/https, 拒绝 localhost/环回/私有/保留地址 (Mimosa 基线)."""
    from gateway.embeddings import _validate_upstream_url
    return _validate_upstream_url(base_url)


async def _call_upstream(base_url: str, api_key: str, upstream_model: str,
                         messages: list[dict], max_tokens: int,
                         timeout: float) -> tuple[Optional[dict], Optional[str]]:
    """返回 (json_response | None, error_text | None)."""
    url = f"{base_url.rstrip('/')}/chat/completions"
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload = {
        "model": upstream_model,
        "messages": messages,
        "max_tokens": max_tokens,
        "stream": False,
    }
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout)) as client:
            r = await client.post(url, headers=headers, json=payload)
        if r.status_code != 200:
            body = r.text[:300]
            return None, f"HTTP {r.status_code}: {body}"
        data = r.json()
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            # 2026-12-18: 带上 finish_reason — length + 无 content 通常是推理模型
            # 的思考把 max_tokens 吃光 (sensenova-6.9-flash 实测), 便于肉眼区分
            finish = None
            try:
                finish = (data.get("choices") or [{}])[0].get("finish_reason")
            except (AttributeError, IndexError, TypeError):
                pass
            return None, f"响应无 choices[0].message.content (finish_reason={finish}): {str(data)[:300]}"
        usage = data.get("usage") or {}
        return {
            "content": content,
            "prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens"),
        }, None
    except (httpx.TimeoutException, httpx.ConnectError, httpx.RemoteProtocolError) as e:
        return None, f"连接失败: {e}"
    except Exception as e:  # 意外异常不吞不炸 — 记入单题结果继续跑
        logger.exception("上游调用异常 (base_url=%s)", base_url)
        return None, f"内部异常: {e}"


__all__ = ["_call_upstream", "_validate_target"]