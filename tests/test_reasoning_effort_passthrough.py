"""2026-12-30: 分组模型 reasoning_effort 选择性透传 + reasoning.effort 翻译

规则:
- 全局开关 settings.reasoning_effort_passthrough (默认 True) 开 + actual_model
  属于某分组活跃成员 → 放行白名单 reasoning_effort {minimal,low,medium,high,xhigh,max}
- none / 未知值丢弃不转发; thinking/enable_thinking/reasoning/extended_thinking 仍剥离
- 顶层 reasoning.effort 翻译为 reasoning_effort (顶层 reasoning_effort 优先)
- 非分组成员模型 / 开关关闭: 保持旧行为全部剥离
"""
import asyncio
import json
import sys
from pathlib import Path

import pytest
from fastapi.responses import JSONResponse
from starlette.datastructures import Headers

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from gateway.proxy import (
    REASONING_EFFORT_ALLOWED,
    _apply_reasoning_effort_policy,
)


# ============================================================
# 纯函数: _apply_reasoning_effort_policy
# ============================================================

def test_allowed_values_passthrough_and_strip_others():
    for val in sorted(REASONING_EFFORT_ALLOWED):
        body = {
            "model": "m",
            "messages": [],
            "thinking": {"type": "enabled"},
            "enable_thinking": True,
            "reasoning": {"effort": "low"},
            "reasoning_effort": val,
            "temperature": 0.2,
        }
        out, forwarded, dropped = _apply_reasoning_effort_policy(body)
        assert forwarded == val
        assert dropped is None
        assert out["reasoning_effort"] == val
        assert "thinking" not in out
        assert "enable_thinking" not in out
        assert "reasoning" not in out
        assert out["temperature"] == 0.2


def test_none_is_dropped_and_other_fields_stripped():
    body = {
        "model": "m",
        "messages": [],
        "reasoning_effort": "none",
        "thinking": {"type": "disabled"},
    }
    out, forwarded, dropped = _apply_reasoning_effort_policy(body)
    assert forwarded is None
    assert dropped == "none"
    assert "reasoning_effort" not in out
    assert "thinking" not in out
    assert out["model"] == "m"


def test_unknown_value_is_dropped():
    body = {"model": "m", "reasoning_effort": "turbo"}
    out, forwarded, dropped = _apply_reasoning_effort_policy(body)
    assert forwarded is None
    assert dropped == "turbo"
    assert "reasoning_effort" not in out


def test_reasoning_effort_translated_from_reasoning_object():
    body = {
        "model": "m",
        "messages": [],
        "reasoning": {"effort": "HIGH"},
        "enable_thinking": False,
    }
    out, forwarded, dropped = _apply_reasoning_effort_policy(body)
    assert forwarded == "high"
    assert out["reasoning_effort"] == "high"
    assert "reasoning" not in out
    assert "enable_thinking" not in out


def test_top_level_reasoning_effort_wins_over_reasoning_object():
    body = {
        "model": "m",
        "reasoning_effort": "low",
        "reasoning": {"effort": "high"},
    }
    out, forwarded, _ = _apply_reasoning_effort_policy(body)
    assert forwarded == "low"
    assert out["reasoning_effort"] == "low"


def test_non_string_value_dropped():
    body = {"model": "m", "reasoning_effort": 3}
    out, forwarded, dropped = _apply_reasoning_effort_policy(body)
    assert forwarded is None
    assert dropped == "3"
    assert "reasoning_effort" not in out


def test_no_thinking_fields_returns_same_object():
    body = {"model": "m", "messages": [], "temperature": 0.7}
    out, forwarded, dropped = _apply_reasoning_effort_policy(body)
    assert out is body
    assert forwarded is None
    assert dropped is None


def test_passthrough_mode_translates_without_stripping():
    body = {
        "model": "m",
        "thinking": {"type": "enabled"},
        "reasoning": {"effort": "high"},
    }
    out, forwarded, _ = _apply_reasoning_effort_policy(
        body, strip_other_thinking_fields=False,
    )
    assert forwarded == "high"
    assert out["reasoning_effort"] == "high"
    assert out["thinking"] == {"type": "enabled"}  # 透传模式不动其他字段
    assert out["reasoning"] == {"effort": "high"}


def test_immutable_input_not_modified():
    body = {"model": "m", "reasoning": {"effort": "high"}}
    _apply_reasoning_effort_policy(body)
    assert "reasoning_effort" not in body
    assert body["reasoning"] == {"effort": "high"}


# ============================================================
# 集成: forward_request 端点注入开关 + model_in_group 门控
# ============================================================

def _make_channel(**overrides):
    ch = {
        "id": 2,
        "name": "glm_bigmodel",
        "base_url": "https://mock.local/v1",
        "api_key": "sk-test",
        "disable_thinking_pass_through": 1,
        "disable_thinking_inject": 0,
        "requires_reasoning_echo": 0,
        "sanitize_tool_history": 0,
        "supports_prompt_cache": 0,
        "auto_drop_params": 0,
        "drop_params": None,
    }
    ch.update(overrides)
    return ch


def _run_forward(monkeypatch, body_dict, *, model_in_group, setting=True, channel=None):
    import gateway.proxy as proxy_mod
    from config import settings

    captured = {}

    async def fake_forward_normal(target_url, forward_headers, body, channel,
                                  start_time, aimc_headers, requested_model,
                                  caller_id, caller_key_id, failed_channels):
        captured["body"] = json.loads(body)
        return JSONResponse(status_code=200, content={"ok": True})

    monkeypatch.setattr(proxy_mod, "_forward_normal", fake_forward_normal)
    monkeypatch.setattr(settings, "reasoning_effort_passthrough", setting)
    channel = channel or _make_channel()
    body = json.dumps(body_dict).encode("utf-8")
    asyncio.run(proxy_mod.forward_request(
        channel, body, Headers({"content-type": "application/json"}),
        requested_model="tier:flagship",
        actual_model=body_dict.get("model", "glm-5.4"),
        model_in_group=model_in_group,
    ))
    return captured["body"]


def test_forward_request_group_model_forwards_reasoning_effort(monkeypatch):
    out = _run_forward(monkeypatch, {
        "model": "glm-5.4",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": False,
        "reasoning": {"effort": "high"},
        "thinking": {"type": "enabled"},
        "enable_thinking": True,
    }, model_in_group=True)
    assert out["reasoning_effort"] == "high"
    assert "reasoning" not in out
    assert "thinking" not in out
    assert "enable_thinking" not in out


def test_forward_request_none_dropped(monkeypatch):
    out = _run_forward(monkeypatch, {
        "model": "minimax-m4",
        "messages": [],
        "stream": False,
        "reasoning_effort": "none",
    }, model_in_group=True)
    assert "reasoning_effort" not in out


def test_forward_request_non_group_model_still_strips(monkeypatch):
    out = _run_forward(monkeypatch, {
        "model": "some-direct-model",
        "messages": [],
        "stream": False,
        "reasoning_effort": "high",
        "thinking": {"type": "enabled"},
    }, model_in_group=False)
    assert "reasoning_effort" not in out
    assert "thinking" not in out


def test_forward_request_global_switch_off_strips_even_in_group(monkeypatch):
    out = _run_forward(monkeypatch, {
        "model": "glm-5.4",
        "messages": [],
        "stream": False,
        "reasoning_effort": "high",
    }, model_in_group=True, setting=False)
    assert "reasoning_effort" not in out


def test_forward_request_default_setting_enabled():
    from config import Settings

    # 默认开 (用户拍板): env 未显式配置时应为 True
    assert Settings.model_fields["reasoning_effort_passthrough"].default is True
