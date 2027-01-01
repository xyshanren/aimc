"""C3 (2027-01-01): 渠道怪癖注册表 (gateway/channel_quirks.py)

覆盖:
- QUIRKS 表结构: 预期 key/stage; body 顺序 requires_reasoning_echo → sanitize_tool_history
  → sanitize_message_reasoning (表内顺序即执行顺序)
- apply_body_quirks: 按 channel 标记门控, 返回 (body, applied_keys); 无标记零拷贝
- apply_param_quirks: drop_params deny-list + ALWAYS_KEEP_PARAMS 永留
- apply_header_quirks: provider_type=local 去 Authorization; 其它渠道保留
- resolve_base_url: api_base 优先 / sensenova 受 SENSENOVA_BASE_URL 影响 / 其它 provider 不受
- active_quirks / quirk_catalog
- proxy 接线: forward_request 调注册表四入口; 旧函数名从 gateway.proxy 仍可导入

跑法: python -m pytest tests/test_channel_quirks.py -v
"""
import inspect
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


def _body(msgs):
    return json.dumps({"model": "m", "messages": msgs}, ensure_ascii=False).encode()


# ============================================================
# 注册表结构
# ============================================================

def test_registry_keys_and_stages():
    from gateway.channel_quirks import QUIRKS
    by_key = {q.key: q for q in QUIRKS}
    assert set(by_key) == {
        "drop_params", "requires_reasoning_echo", "sanitize_tool_history",
        "sanitize_message_reasoning", "provider_type:local", "provider:sensenova",
    }
    assert by_key["drop_params"].stage == "param"
    assert by_key["provider_type:local"].stage == "header"
    assert by_key["provider:sensenova"].stage == "base_url"
    for k in ("requires_reasoning_echo", "sanitize_tool_history",
              "sanitize_message_reasoning"):
        assert by_key[k].stage == "body"
        assert by_key[k].label, "每条怪癖应有中文说明"


def test_body_quirk_order_preserved():
    """表内 body 顺序 = 执行顺序 (reasoning echo → tool 清洗 → message reasoning 去重)"""
    from gateway.channel_quirks import QUIRKS
    body_keys = [q.key for q in QUIRKS if q.stage == "body"]
    assert body_keys == [
        "requires_reasoning_echo", "sanitize_tool_history", "sanitize_message_reasoning",
    ]


# ============================================================
# apply_body_quirks
# ============================================================

def test_body_quirks_gated_by_channel_flag():
    from gateway.channel_quirks import apply_body_quirks
    # 混合历史: 一条 assistant 有 rc 一条没有 + 一条双 reasoning 字段 assistant
    body = _body([
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "a", "reasoning_content": "rc"},
        {"role": "assistant", "content": "b", "reasoning_content": "rc", "reasoning": "r"},
        {"role": "assistant", "content": "c"},
    ])
    # 无标记 → 原样零拷贝
    out, applied = apply_body_quirks(body, {})
    assert out is body and applied == []

    # 全开 → 命中 rc 补齐 + reasoning 删除; tool 历史干净时 sanitize_tool_history 零拷贝 (不记 applied)
    out2, applied2 = apply_body_quirks(body, {
        "requires_reasoning_echo": 1,
        "sanitize_tool_history": 1,
        "sanitize_message_reasoning": 1,
    })
    assert applied2 == ["requires_reasoning_echo", "sanitize_message_reasoning"]
    msgs = json.loads(out2)["messages"]
    assert all("reasoning_content" in m for m in msgs if m["role"] == "assistant")
    assert "reasoning" not in msgs[2]

    # 只开 message reasoning 去重 → 只命中一条
    out3, applied3 = apply_body_quirks(body, {"sanitize_message_reasoning": 1})
    assert applied3 == ["sanitize_message_reasoning"]
    assert "reasoning" not in json.loads(out3)["messages"][2]


def test_body_quirks_tool_history_sanitize():
    from gateway.channel_quirks import apply_body_quirks
    body = _body([
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "tc1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]},
        # 缺失 tool 结果
        {"role": "user", "content": "next"},
    ])
    out, applied = apply_body_quirks(body, {"sanitize_tool_history": 1})
    assert applied == ["sanitize_tool_history"]
    msgs = json.loads(out)["messages"]
    assert any(m.get("role") == "tool" and m.get("tool_call_id") == "tc1" for m in msgs)
    assert msgs[1]["content"] == ""


# ============================================================
# apply_param_quirks (drop_params)
# ============================================================

def test_param_quirks_drop_params():
    from gateway.channel_quirks import apply_param_quirks
    body = json.dumps({
        "model": "m", "messages": [{"role": "user", "content": "x"}],
        "reasoning_effort": "high", "temperature": 0.2,
    }).encode()
    out, dropped = apply_param_quirks(body, {"drop_params": '["reasoning_effort","model"]'})
    assert dropped == ["reasoning_effort"], "messages/model/stream 永远保留"
    d = json.loads(out)
    assert "reasoning_effort" not in d and d["model"] == "m" and "messages" in d
    # 无配置 → 原样
    out2, dropped2 = apply_param_quirks(body, {})
    assert out2 is body and dropped2 == []


# ============================================================
# apply_header_quirks (provider_type=local)
# ============================================================

def test_header_quirks_local_drops_authorization():
    from gateway.channel_quirks import apply_header_quirks
    h = {"Content-Type": "application/json", "Authorization": "Bearer x"}
    out = apply_header_quirks(h, {"provider_type": "local"})
    assert "Authorization" not in out and out["Content-Type"] == "application/json"
    # 非 local → 原对象返回
    out2 = apply_header_quirks(h, {"provider_type": "official"})
    assert out2 is h and "Authorization" in out2


# ============================================================
# resolve_base_url (api_base 优先 + sensenova env 覆盖)
# ============================================================

def test_resolve_base_url_priority_and_sensenova_env(monkeypatch):
    from gateway.channel_quirks import resolve_base_url
    monkeypatch.setenv("SENSENOVA_BASE_URL", "https://env.example/v1/")
    # api_base 最高优先
    assert resolve_base_url({
        "api_base": "https://api-base.example/v1/", "base_url": "https://db.example/v1",
        "provider": "sensenova",
    }) == "https://api-base.example/v1"
    # sensenova 无 api_base → env 覆盖 db.base_url
    assert resolve_base_url({
        "base_url": "https://db.example/v1", "provider": "sensenova",
    }) == "https://env.example/v1"
    # 其他 provider 不受 env 影响
    assert resolve_base_url({
        "base_url": "https://db.example/v1", "provider": "glm",
    }) == "https://db.example/v1"
    # env 未设 → db.base_url
    monkeypatch.delenv("SENSENOVA_BASE_URL")
    assert resolve_base_url({
        "base_url": "https://db.example/v1/", "provider": "sensenova",
    }) == "https://db.example/v1"


# ============================================================
# 可观测
# ============================================================

def test_active_quirks_and_catalog():
    from gateway.channel_quirks import active_quirks, quirk_catalog
    assert active_quirks({}) == []
    assert active_quirks({
        "requires_reasoning_echo": 1, "provider_type": "local",
        "provider": "sensenova", "drop_params": "[]",
    }) == ["drop_params", "requires_reasoning_echo", "provider_type:local", "provider:sensenova"]
    cat = quirk_catalog()
    assert len(cat) == 6 and all({"key", "stage", "label"} <= set(c) for c in cat)


# ============================================================
# proxy 接线 + 旧名兼容
# ============================================================

def test_proxy_calls_registry_and_reexports():
    import gateway.proxy as proxy_mod
    src = inspect.getsource(proxy_mod.forward_request)
    assert "apply_param_quirks(body, channel)" in src
    assert "apply_body_quirks(body, channel)" in src
    assert "apply_header_quirks(forward_headers, channel)" in src
    # 旧名 re-export 仍可用 (tests / 外部调用方兼容)
    for name in ("_drop_params", "_parse_drop_params", "_sanitize_tool_history",
                 "_sanitize_message_reasoning", "_fill_reasoning_content",
                 "_tool_content_text", "ALWAYS_KEEP_PARAMS"):
        assert hasattr(proxy_mod, name), f"gateway.proxy.{name} 应保持可导入"
    assert proxy_mod._resolve_effective_base_url({
        "api_base": "https://x/v1", "base_url": "https://y/v1"}) == "https://x/v1"
