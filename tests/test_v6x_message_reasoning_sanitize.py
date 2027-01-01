"""V6.x (2026-12-31): sensenova assistant 双 reasoning 字段 400 清洗测试

背景 (生产实录, 2026-12-31 10:49~11:29, tx-ai):
- sensenova-6.9-flash 对 assistant 消息同时带 reasoning + reasoning_content 返
  400 "inference request is invalid" (72 例, key_id=1 Hermes agent)
- 双账号直探复现 (ops-machines/sensenova-probe-20261231/sensenova_400_probe.py):
  - 只有 reasoning_content → 200
  - 只有 reasoning → 200
  - 两者并存 → 400 (与值是否相同无关)
- 修复 = channels.sanitize_message_reasoning=1 时 proxy 转发前删除并存的
  非标准 reasoning 字段, 保留 reasoning_content (上游实测 200)

跑法:
    pytest tests/test_v6x_message_reasoning_sanitize.py -v
"""
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from gateway.proxy import _sanitize_message_reasoning


def _body(msgs):
    return json.dumps({"model": "sensenova-6.9-flash", "messages": msgs},
                      ensure_ascii=False).encode("utf-8")


# ============================================================
# 核心形态
# ============================================================

def test_duplicate_reasoning_removed():
    """assistant 同时带 reasoning + reasoning_content → 删 reasoning 保留 rc"""
    body = _body([
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "你好"},
        {"role": "assistant", "content": "你好，我是助手。",
         "reasoning": "say hi", "reasoning_content": "say hi"},
        {"role": "user", "content": "再打个招呼"},
    ])
    out = json.loads(_sanitize_message_reasoning(body))["messages"]
    asst = out[2]
    assert "reasoning" not in asst
    assert asst["reasoning_content"] == "say hi"
    assert asst["content"] == "你好，我是助手。"
    assert out[1] == {"role": "user", "content": "你好"}


def test_multiple_assistants_mixed():
    """首条双字段 + 后续纯 content 的混合历史: 只改双字段那条"""
    body = _body([
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1", "reasoning": "r", "reasoning_content": "r"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a2"},
        {"role": "user", "content": "u3"},
    ])
    out = json.loads(_sanitize_message_reasoning(body))["messages"]
    assert "reasoning" not in out[1]
    assert out[1]["reasoning_content"] == "r"
    assert out[3] == {"role": "assistant", "content": "a2"}


def test_reasoning_content_only_untouched():
    """只有 reasoning_content (上游 200) — 原样返回"""
    body = _body([
        {"role": "user", "content": "u"},
        {"role": "assistant", "content": "a", "reasoning_content": "rc"},
        {"role": "user", "content": "u2"},
    ])
    assert _sanitize_message_reasoning(body) == body


def test_reasoning_only_untouched():
    """只有 reasoning (上游 200) — 原样返回"""
    body = _body([
        {"role": "user", "content": "u"},
        {"role": "assistant", "content": "a", "reasoning": "r"},
        {"role": "user", "content": "u2"},
    ])
    assert _sanitize_message_reasoning(body) == body


def test_clean_history_untouched():
    """无 reasoning 字段的历史 — 字节级不变 (零拷贝)"""
    body = _body([
        {"role": "system", "content": "s"},
        {"role": "user", "content": "u"},
        {"role": "assistant", "content": "a"},
        {"role": "user", "content": "u2"},
    ])
    assert _sanitize_message_reasoning(body) == body


def test_non_assistant_reasoning_untouched():
    """user/tool 消息带 reasoning 不归清洗器管 (上游未拒, 不误删)"""
    body = _body([
        {"role": "user", "content": "u", "reasoning": "x", "reasoning_content": "y"},
    ])
    assert _sanitize_message_reasoning(body) == body


def test_invalid_json_untouched():
    assert _sanitize_message_reasoning(b"not-json") == b"not-json"


def test_empty_messages_untouched():
    assert _sanitize_message_reasoning(_body([])) == _body([])


# ============================================================
# 挂点: proxy 源码校验 (渠道标记门控) + router 渠道 dict 携带
# ============================================================

def test_proxy_hook_gated_by_channel_flag():
    """C3: proxy 走 channel_quirks 注册表; body 表内顺序 tool 清洗 → message reasoning 去重"""
    import inspect
    import gateway.proxy as proxy_mod
    src = inspect.getsource(proxy_mod)
    assert "apply_body_quirks(body, channel)" in src, "proxy 应调用怪癖注册表入口"
    from gateway.channel_quirks import QUIRKS
    body_keys = [q.key for q in QUIRKS if q.stage == "body"]
    assert body_keys.index("sanitize_message_reasoning") > body_keys.index("sanitize_tool_history"), \
        "清洗钩子应在 tool 历史清洗之后"


def test_router_channel_dict_carries_flag():
    import inspect
    import gateway.router as router_mod
    src = inspect.getsource(router_mod)
    assert '"sanitize_message_reasoning": ch.sanitize_message_reasoning' in src


# ============================================================
# ORM 列 + schema_align 登记
# ============================================================

def test_orm_column_and_schema_align_registered():
    from db.models import Channel
    from db.schema_align import _ALIGN_DDL
    assert "sanitize_message_reasoning" in Channel.__table__.columns
    key = ("ALTER TABLE channels ADD COLUMN sanitize_message_reasoning "
           "INTEGER DEFAULT '0' NOT NULL")
    assert key in _ALIGN_DDL
