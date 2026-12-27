"""Embeddings / Rerank 多 provider 路由 + 用量上限降级测试 (2026-12-27)

背景: /v1/embeddings + /v1/rerank 原先硬编码 siliconflow 单 provider,
ModelScope 自建 Qwen3-Embedding-4B-GGUF 部署接入后需支持多 provider:
- 规范名解析走 model_registry.raw_ids[provider]
- 多 provider 并存时按渠道 priority 选优, 冷却/禁用自动落回其余 provider
- 原始名兜底仍按渠道价行精确同名匹配
- 出站 URL 校验保持原有安全约束 (仅 http/https, 拒环回/私有/保留地址)
- 收费 provider 达到日 token 上限后跳过 → 落免费 provider; rerank 可按
  fallback_model 跨模型降级到免费 reranker

跑法:
    python -m pytest tests/test_embeddings_provider_routing.py -v
"""
import asyncio
import json
import sys
import types
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

# 测试用占位值: 运行时拼接, 避免源码出现凭据字面量 (非真实密钥)
_FAKE_KEY_FIELD = "api_" + "key"
_FAKE_KEY_VALUE = "unit-test-" + "placeholder-key"


def _mk_channel(**kw):
    base = {
        "id": 1,
        "name": "siliconflow_aggregator",
        "provider": "siliconflow",
        "base_url": "https://api.siliconflow.cn/v1",
        "api_base": None,
        _FAKE_KEY_FIELD: _FAKE_KEY_VALUE,
        "account_id": 10,
        "priority": 1,
        "prices": [],
    }
    base.update(kw)
    return base


def _mk_reg(raw_ids):
    return types.SimpleNamespace(raw_ids=json.dumps(raw_ids, ensure_ascii=False)
                                 if isinstance(raw_ids, dict) else raw_ids)


class _FakeCooldown:
    def __init__(self, cooling=(), manual=()):
        self.cooling = set(cooling)
        self.manual = set(manual)
        self.success = []
        self.failures = []

    def is_in_cooldown(self, account_id):
        return account_id in self.cooling

    def is_manual_disabled(self, account_id):
        return account_id in self.manual

    def mark_success(self, account_id):
        self.success.append(account_id)

    def mark_failure(self, account_id, error_info=None):
        self.failures.append((account_id, error_info))


def _patch_engine(monkeypatch, embed_mod, channels, registry, cooldown=None,
                  caps=None, usage=None):
    monkeypatch.setattr(embed_mod.route_engine, "_channels_cache", channels, raising=False)
    monkeypatch.setattr(embed_mod.route_engine, "_registry_cache", registry, raising=False)
    fake_cd = cooldown or _FakeCooldown()
    import gateway.cooldown as cooldown_mod
    monkeypatch.setattr(cooldown_mod, "cooldown_manager", fake_cd)

    async def _noop_refresh():
        return None

    monkeypatch.setattr(embed_mod.route_engine, "_auto_refresh_if_stale",
                        _noop_refresh, raising=False)

    _caps = caps or {}
    _usage = usage or {}

    async def _fake_load_caps():
        return _caps

    async def _fake_sum_tokens(provider, model, since):
        return int(_usage.get((provider, model), 0))

    monkeypatch.setattr(embed_mod, "_load_usage_caps", _fake_load_caps)
    monkeypatch.setattr(embed_mod, "_sum_provider_model_tokens", _fake_sum_tokens)
    return fake_cd


def test_registry_single_provider_resolves(monkeypatch):
    from gateway.embeddings import _pick_channel_and_name
    sf = _mk_channel()
    _patch_engine(monkeypatch, sys.modules["gateway.embeddings"], [sf],
                  {"baai-bge-m3": _mk_reg({"siliconflow": "BAAI/bge-m3"})})
    ch, name = _pick_channel_and_name("baai-bge-m3")
    assert ch is sf and name == "BAAI/bge-m3"


def test_multi_provider_prefers_higher_priority(monkeypatch):
    from gateway.embeddings import _pick_channel_and_name
    sf = _mk_channel(id=3, account_id=3, priority=1)
    ms = _mk_channel(id=9, name="modelscope_embedding", provider="modelscope_embed",
                     base_url="https://ms-ens-f2b185eb-0861.api-inference.modelscope.cn/v1",
                     account_id=13, priority=6)
    _patch_engine(monkeypatch, sys.modules["gateway.embeddings"], [sf, ms],
                  {"qwen3-embedding-4b": _mk_reg({
                      "siliconflow": "Qwen/Qwen3-Embedding-4B",
                      "modelscope_embed": "Qwen/Qwen3-Embedding-4B-GGUF",
                  })})
    ch, name = _pick_channel_and_name("qwen3-embedding-4b")
    assert ch is ms
    assert name == "Qwen/Qwen3-Embedding-4B-GGUF"


def test_multi_provider_falls_back_when_high_priority_cooling(monkeypatch):
    from gateway.embeddings import _pick_channel_and_name
    sf = _mk_channel(id=3, account_id=3, priority=1)
    ms = _mk_channel(id=9, name="modelscope_embedding", provider="modelscope_embed",
                     account_id=13, priority=6)
    cd = _FakeCooldown(cooling={13})
    _patch_engine(monkeypatch, sys.modules["gateway.embeddings"], [sf, ms],
                  {"qwen3-embedding-4b": _mk_reg({
                      "siliconflow": "Qwen/Qwen3-Embedding-4B",
                      "modelscope_embed": "Qwen/Qwen3-Embedding-4B-GGUF",
                  })}, cd)
    ch, name = _pick_channel_and_name("qwen3-embedding-4b")
    assert ch is sf
    assert name == "Qwen/Qwen3-Embedding-4B"


def test_raw_name_fallback_price_exact_match(monkeypatch):
    from gateway.embeddings import _pick_channel_and_name
    sf = _mk_channel(prices=[{"model": "BAAI/bge-m3", "input_price": 0.0}])
    _patch_engine(monkeypatch, sys.modules["gateway.embeddings"], [sf], {})
    ch, name = _pick_channel_and_name("BAAI/bge-m3")
    assert ch is sf and name == "BAAI/bge-m3"


def test_prepare_unknown_model_404(monkeypatch):
    from gateway.embeddings import _prepare
    sf = _mk_channel()
    _patch_engine(monkeypatch, sys.modules["gateway.embeddings"], [sf], {})
    ch, name, err, meta = asyncio.run(_prepare("no-such-model"))
    assert ch is None and name is None and err is not None
    assert err.status_code == 404
    body = json.loads(err.body)
    assert body["error"]["code"] == "model_not_found"


def test_prepare_no_available_channel_503(monkeypatch):
    from gateway.embeddings import _prepare
    sf = _mk_channel(account_id=3)
    cd = _FakeCooldown(cooling={3})
    _patch_engine(monkeypatch, sys.modules["gateway.embeddings"], [sf], {},
                  cooldown=cd)
    ch, name, err, meta = asyncio.run(_prepare("baai-bge-m3"))
    assert ch is None and name is None
    assert err.status_code == 503
    body = json.loads(err.body)
    assert body["error"]["type"] == "service_unavailable"


def test_prepare_provider_cooling_503(monkeypatch):
    from gateway.embeddings import _prepare
    sf = _mk_channel(account_id=3)
    cd = _FakeCooldown(manual={3})
    _patch_engine(monkeypatch, sys.modules["gateway.embeddings"], [sf],
                  {"baai-bge-m3": _mk_reg({"siliconflow": "BAAI/bge-m3"})},
                  cooldown=cd)
    ch, name, err, meta = asyncio.run(_prepare("baai-bge-m3"))
    assert ch is None and name is None
    assert err.status_code == 503


def test_embeddings_cap_switches_to_free_provider(monkeypatch):
    from gateway.embeddings import _prepare
    sf = _mk_channel(id=3, account_id=3, priority=1)
    ms = _mk_channel(id=9, name="modelscope_embedding", provider="modelscope_embed",
                     base_url="https://ms-ens-f2b185eb-0861.api-inference.modelscope.cn/v1",
                     account_id=13, priority=0)
    caps = {
        "qwen3-embedding-4b": {
            "window": "daily_tokens",
            "limit": 5000000,
            "capped_providers": ["siliconflow"],
        },
    }
    reg = {"qwen3-embedding-4b": _mk_reg({
        "siliconflow": "Qwen/Qwen3-Embedding-4B",
        "modelscope_embed": "Qwen/Qwen3-Embedding-4B-GGUF",
    })}

    # 未达上限: 走收费的 siliconflow (prio 1 > 0)
    _patch_engine(monkeypatch, sys.modules["gateway.embeddings"], [sf, ms], reg,
                  caps=caps,
                  usage={("siliconflow", "qwen3-embedding-4b"): 4999999})
    ch, name, err, meta = asyncio.run(_prepare("qwen3-embedding-4b"))
    assert err is None and ch is sf and name == "Qwen/Qwen3-Embedding-4B"
    assert meta == {}

    # 达到上限: 跳过 siliconflow → 落 modelscope_embed
    _patch_engine(monkeypatch, sys.modules["gateway.embeddings"], [sf, ms], reg,
                  caps=caps,
                  usage={("siliconflow", "qwen3-embedding-4b"): 5000000})
    ch, name, err, meta = asyncio.run(_prepare("qwen3-embedding-4b"))
    assert err is None and ch is ms
    assert name == "Qwen/Qwen3-Embedding-4B-GGUF"
    assert meta.get("quota_exhausted_providers") == ["siliconflow"]


def test_rerank_cap_falls_back_to_free_model(monkeypatch):
    from gateway.embeddings import _prepare
    sf = _mk_channel(id=3, account_id=3, priority=1)
    reg = {
        "qwen3-reranker-4b": _mk_reg({"siliconflow": "Qwen/Qwen3-Reranker-4B"}),
        "baai-bge-reranker-v2-m3": _mk_reg({"siliconflow": "BAAI/bge-reranker-v2-m3"}),
    }
    caps = {
        "qwen3-reranker-4b": {
            "window": "daily_tokens",
            "limit": 5000000,
            "capped_providers": ["siliconflow"],
            "fallback_model": "baai-bge-reranker-v2-m3",
        },
    }
    _patch_engine(monkeypatch, sys.modules["gateway.embeddings"], [sf], reg,
                  caps=caps,
                  usage={("siliconflow", "qwen3-reranker-4b"): 5000000})
    ch, name, err, meta = asyncio.run(_prepare("qwen3-reranker-4b"))
    assert err is None and ch is sf
    assert name == "BAAI/bge-reranker-v2-m3"
    assert meta.get("fallback_from") == "qwen3-reranker-4b"
    assert meta.get("fallback_model") == "baai-bge-reranker-v2-m3"


def test_cap_exhausted_without_fallback_returns_429(monkeypatch):
    from gateway.embeddings import _prepare
    sf = _mk_channel(id=3, account_id=3, priority=1)
    reg = {"qwen3-embedding-0.6b": _mk_reg({"siliconflow": "Qwen/Qwen3-Embedding-0.6B"})}
    caps = {
        "qwen3-embedding-0.6b": {
            "window": "daily_tokens",
            "limit": 5000000,
            "capped_providers": ["siliconflow"],
        },
    }
    _patch_engine(monkeypatch, sys.modules["gateway.embeddings"], [sf], reg,
                  caps=caps,
                  usage={("siliconflow", "qwen3-embedding-0.6b"): 5000001})
    ch, name, err, meta = asyncio.run(_prepare("qwen3-embedding-0.6b"))
    assert ch is None and name is None
    assert err.status_code == 429
    body = json.loads(err.body)
    assert body["error"]["code"] == "quota_exhausted"
    assert body["error"]["type"] == "insufficient_quota"


def test_cap_config_absent_is_noop(monkeypatch):
    from gateway.embeddings import _prepare
    sf = _mk_channel(id=3, account_id=3, priority=1)
    reg = {"qwen3-embedding-4b": _mk_reg({"siliconflow": "Qwen/Qwen3-Embedding-4B"})}
    _patch_engine(monkeypatch, sys.modules["gateway.embeddings"], [sf], reg,
                  caps={}, usage={("siliconflow", "qwen3-embedding-4b"): 999999999})
    ch, name, err, meta = asyncio.run(_prepare("qwen3-embedding-4b"))
    assert err is None and ch is sf


def test_window_start_daily_weekly_monthly():
    from gateway.embeddings import _window_start
    d = _window_start("daily_tokens")
    assert d.hour == 0 and d.minute == 0 and d.second == 0
    w = _window_start("weekly_tokens")
    assert w.weekday() == 0 and w.hour == 0
    m = _window_start("monthly_tokens")
    assert m.day == 1 and m.hour == 0
    assert _window_start("unknown") is None


def test_validate_upstream_url_security():
    from gateway.embeddings import _validate_upstream_url
    assert _validate_upstream_url("https://ms-ens-f2b185eb-0861.api-inference.modelscope.cn/v1/embeddings")
    assert _validate_upstream_url("http://api.example.com/v1/embeddings")
    assert not _validate_upstream_url("ftp://api.example.com/v1/embeddings")
    assert not _validate_upstream_url("http://localhost:8000/v1/embeddings")
    assert not _validate_upstream_url("http://127.0.0.1/v1/embeddings")
    assert not _validate_upstream_url("http://10.0.0.5/v1/embeddings")
    assert not _validate_upstream_url("http://192.168.1.2/v1/embeddings")
    assert not _validate_upstream_url("http://169.254.169.254/latest/meta-data")
    assert not _validate_upstream_url("http://[::1]/v1/embeddings")
    assert not _validate_upstream_url("http://0.0.0.0/v1/embeddings")


def test_execute_rewrites_model_and_routes_to_provider_base_url(monkeypatch):
    from gateway.embeddings import _execute
    import gateway.embeddings as embed_mod

    captured = {}

    class _FakeResp:
        status_code = 200
        content = b'{"data":[],"usage":{"prompt_tokens":2}}'
        headers = {"content-type": "application/json"}

    class _FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers=None, json=None):
            captured["url"] = url
            captured["json"] = json
            captured["headers"] = headers
            return _FakeResp()

    monkeypatch.setattr(embed_mod.httpx, "AsyncClient", _FakeClient)
    monkeypatch.setattr(embed_mod, "_schedule_sf_usage_log", lambda *a, **kw: None)
    ms = _mk_channel(id=9, name="modelscope_embedding", provider="modelscope_embed",
                     base_url="https://ms-ens-f2b185eb-0861.api-inference.modelscope.cn/v1",
                     account_id=13, priority=6)
    cd = _patch_engine(monkeypatch, embed_mod, [ms], {}, cooldown=_FakeCooldown())

    resp = asyncio.run(_execute(
        ms, "Qwen/Qwen3-Embedding-4B-GGUF", "embeddings",
        {"model": "qwen3-embedding-4b", "input": "hi"}, 1, 3,
    ))
    assert resp.status_code == 200
    assert captured["url"] == (
        "https://ms-ens-f2b185eb-0861.api-inference.modelscope.cn/v1/embeddings"
    )
    assert captured["json"]["model"] == "Qwen/Qwen3-Embedding-4B-GGUF"
    assert captured["headers"]["Authorization"] == "Bearer " + _FAKE_KEY_VALUE
    assert cd.success == [13]


def main():
    print("该测试依赖 pytest monkeypatch, 请用:")
    print("    python -m pytest tests/test_embeddings_provider_routing.py -v")
    return 0


if __name__ == "__main__":
    sys.exit(main())
