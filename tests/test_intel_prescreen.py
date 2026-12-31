"""情报预筛开关 (intelligence/prescreen.py + healer 钩子) 测试 (2026-12-31)

覆盖:
- 默认关: 不调用决策端点
- 开关开 + has_intel < threshold → 跳过; >= threshold → 不跳过
- sources 白名单过滤
- 调用失败 / 超时 / 非 200 → fail-open (不跳过)
- healer 集成: 预筛跳过时不调用 parse_content 且返回 True (提交 hash)

跑法: python -m pytest tests/test_intel_prescreen.py -v
"""
import asyncio
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent.resolve()
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _cfg(**kw):
    base = {"enabled": True, "threshold": 0.2, "timeout": 15, "sources": []}
    base.update(kw)
    return base


@pytest.fixture
def ps(monkeypatch):
    import intelligence.prescreen as prescreen
    monkeypatch.setattr(prescreen, "_update_stats", _noop_stats)
    monkeypatch.setattr(prescreen, "_gateway_endpoint",
                        lambda: ("http://127.0.0.1:9/v1/systemone", "unit-test-key"))
    return prescreen


async def _noop_stats(skipped, prob):
    return None


def _patch_cfg(ps, monkeypatch, cfg):
    async def _load(force=False):
        return cfg
    monkeypatch.setattr(ps, "load_config", _load)


def test_disabled_does_not_call_gateway(ps, monkeypatch):
    _patch_cfg(ps, monkeypatch, _cfg(enabled=False))

    async def _boom(*a, **kw):
        raise AssertionError("disabled 时不应调用决策端点")

    monkeypatch.setattr(ps, "_post_systemone", _boom)
    skip, info = asyncio.run(ps.prescreen("<html>404</html>", "minimax",
                                          "https://x", "announcement"))
    assert skip is False and info == {}


def test_enabled_skip_when_prob_low(ps, monkeypatch):
    _patch_cfg(ps, monkeypatch, _cfg(threshold=0.2))
    seen = {}

    async def _post(url, key, body, timeout):
        seen["url"] = url
        seen["body"] = body
        return 200, {"answers": {"has_intel": {"type": "noul", "noul": 0.05}},
                     "usage": {"input_tokens": 120, "output_tokens": 0}}

    monkeypatch.setattr(ps, "_post_systemone", _post)
    skip, info = asyncio.run(ps.prescreen("<html>404 页面不存在</html>",
                                          "minimax", "https://x", "announcement"))
    assert skip is True
    assert info["prob"] == 0.05 and info["threshold"] == 0.2
    assert seen["body"]["model"] == "sensenova-decision"
    assert "has_intel" in seen["body"]["questions"]
    assert seen["url"].endswith("/v1/systemone")


def test_enabled_keep_when_prob_high(ps, monkeypatch):
    _patch_cfg(ps, monkeypatch, _cfg(threshold=0.2))

    async def _post(url, key, body, timeout):
        return 200, {"answers": {"has_intel": {"type": "noul", "noul": 0.97}}}

    monkeypatch.setattr(ps, "_post_systemone", _post)
    skip, info = asyncio.run(ps.prescreen("<html>价格页</html>", "stepfun",
                                          "https://x", "price_aggregator"))
    assert skip is False and info["prob"] == 0.97


def test_sources_filter(ps, monkeypatch):
    _patch_cfg(ps, monkeypatch, _cfg(sources=["sensenova"]))

    async def _boom(*a, **kw):
        raise AssertionError("不在白名单时不应调用决策端点")

    monkeypatch.setattr(ps, "_post_systemone", _boom)
    skip, info = asyncio.run(ps.prescreen("<html>x</html>", "minimax",
                                          "https://x", "announcement"))
    assert skip is False and info == {}
    # 白名单命中则调用
    async def _post(url, key, body, timeout):
        return 200, {"answers": {"has_intel": {"type": "noul", "noul": 0.01}}}

    monkeypatch.setattr(ps, "_post_systemone", _post)
    skip2, _ = asyncio.run(ps.prescreen("<html>x</html>", "sensenova",
                                        "https://x", "docs"))
    assert skip2 is True


def test_fail_open_on_error(ps, monkeypatch):
    _patch_cfg(ps, monkeypatch, _cfg())

    async def _post(url, key, body, timeout):
        raise RuntimeError("connect timeout")

    monkeypatch.setattr(ps, "_post_systemone", _post)
    skip, info = asyncio.run(ps.prescreen("<html>x</html>", "minimax",
                                          "https://x", "announcement"))
    assert skip is False and "error" in info


def test_fail_open_on_non_200(ps, monkeypatch):
    _patch_cfg(ps, monkeypatch, _cfg())

    async def _post(url, key, body, timeout):
        return 503, {"error": {"message": "no channel"}}

    monkeypatch.setattr(ps, "_post_systemone", _post)
    skip, info = asyncio.run(ps.prescreen("<html>x</html>", "minimax",
                                          "https://x", "announcement"))
    assert skip is False and info.get("status") == 503


def test_normalize_cfg_defaults():
    from intelligence.prescreen import _normalize_cfg
    cfg = _normalize_cfg(None)
    assert cfg["enabled"] is False and cfg["threshold"] == 0.2
    assert cfg["sources"] == []
    cfg2 = _normalize_cfg({"enabled": True, "threshold": "0.3",
                           "sources": ["a", "b"], "timeout": "bad"})
    assert cfg2["enabled"] is True and cfg2["threshold"] == 0.3
    assert cfg2["sources"] == ["a", "b"] and cfg2["timeout"] == 15.0


def test_healer_skip_returns_true_without_parse(monkeypatch):
    import intelligence.healer as healer

    called = {"parse": False}

    async def _prescreen(content, provider, url, source_type):
        return True, {"prob": 0.02, "threshold": 0.2}

    async def _parse(*a, **kw):
        called["parse"] = True
        raise AssertionError("预筛跳过后不应调用 parse_content")

    monkeypatch.setattr("intelligence.prescreen.prescreen", _prescreen)
    monkeypatch.setattr("intelligence.parser.parse_content", _parse)
    src = types.SimpleNamespace(provider="minimax", url="https://x",
                                source_type="announcement")
    ok = asyncio.run(healer.handle_parse_result("<html>404</html>", src))
    assert ok is True
    assert called["parse"] is False


def test_healer_not_skip_calls_parse(monkeypatch):
    import intelligence.healer as healer

    called = {"parse": False}

    async def _prescreen(content, provider, url, source_type):
        return False, {}

    async def _parse(*a, **kw):
        called["parse"] = True
        raise RuntimeError("parse sentinel")

    monkeypatch.setattr("intelligence.prescreen.prescreen", _prescreen)
    monkeypatch.setattr("intelligence.parser.parse_content", _parse)
    src = types.SimpleNamespace(provider="minimax", url="https://x",
                                source_type="announcement")
    # parse 抛异常 → healer 捕获后走 CSS 降级 (无 selector → False)
    ok = asyncio.run(healer.handle_parse_result("<html>x</html>", src))
    assert called["parse"] is True
    assert ok is False
