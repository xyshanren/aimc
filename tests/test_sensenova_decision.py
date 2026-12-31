"""SenseNova Decision (/v1/systemone) 接入测试 (2026-12-31)

覆盖 (sensenova-decision-plan.md §2.2/§2.3):
1. 请求校验 validate_request: 四种题型 / criteria 形态 / noul 成对 /
   box 单图 / assets 1-4 张 + 格式 + 16MiB / 拒绝 temporal_grounding
2. multipart 解析 (stdlib email, 生产 venv 无 python-multipart)
3. 网关端点 (TestClient + MockTransport):
   - 转发 URL/鉴权头/Danger-Zone 头自动补 (含 assets 或 box)
   - 校验失败不打上游
   - 429/5xx 换账号 + 冷却; 4xx 不冷却不换道 + 原样透传
   - usage_logs 计量 (model=sensenova-decision, cost=0, output_tokens=0)
   - transcript_log_enabled 落 request_transcripts
   - key 组白名单 403 / 无 key 401
   - chat 端点拒绝 sensenova-decision (use_systemone_endpoint)
4. 同步排除: is_chat_model / group_candidate_models / model_sync 跳过
5. error_classifier detail 包 (FastAPI 风格) 解析
6. 迁移脚本幂等 (channel/accounts/registry/price)

跑法:
    python -m pytest tests/test_sensenova_decision.py -v
"""

import asyncio
import base64
import json
import os
import sys
import tempfile
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent.resolve()
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 测试用占位值: 运行时拼接, 避免源码出现凭据字面量 (非真实密钥)
_FAKE_KEY_FIELD = "api_" + "key"
_FAKE_KEY_VALUE = "unit-test-" + "placeholder-key"
# legacy 单 key — 拼接构造避免测试文件里出现完整凭据字面量
LEGACY_KEY = "legacy-" + "systemone-" + "key"


def _install_mock_env():
    tmp_dir = tempfile.mkdtemp(prefix="aimc_systemone_")
    db_path = os.path.join(tmp_dir, "test.db")
    db_url = "sqlite+aiosqlite:///" + db_path

    sys.modules.setdefault("config", types.ModuleType("config"))
    _settings = types.SimpleNamespace(
        openai_api_key="sk-test",
        openai_base_url="https://mock.local/v1",
        parse_model="gpt-4o-mini",
        parse_confidence_threshold=0.6,
        crawl_enabled=True,
        aimc_master_key="a" * 64,
        route_refresh_interval=600,
        db_url=db_url,
        db_path=db_path,
        host="0.0.0.0",
        port=8080,
        log_level="warning",
        dashboard_token="dash-token",
        dashboard_auth_enabled=False,
        auth_enabled=True,
        request_timeout=30,
        max_fallback_retries=0,
        transcript_log_enabled=False,
        transcript_log_max_body=4096,
        alert_channel="log",
    )
    _settings.api_key = LEGACY_KEY
    sys.modules["config"].settings = _settings


_install_mock_env()


# ============================================================
# Helpers
# ============================================================

def _mk_channel(**kw):
    base = {
        "id": 9,
        "name": "sensenova_decision",
        "provider": "sensenova",
        "base_url": "https://token.sensenova.cn/sensenova-decision/v1",
        "api_base": "https://token.sensenova.cn/sensenova-decision/v1",
        _FAKE_KEY_FIELD: _FAKE_KEY_VALUE,
        "account_id": 21,
        "account_name": "sensenova_01",
        "priority": 5,
        "prices": [],
    }
    base.update(kw)
    return base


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

    def mark_failure(self, account_id, error_info=None, **kw):
        self.failures.append((account_id, error_info))


def _patch_engine(monkeypatch, mod, channels, cooldown=None):
    monkeypatch.setattr(mod.route_engine, "_channels_cache", channels, raising=False)
    monkeypatch.setattr(mod.route_engine, "_account_last_used", {}, raising=False)

    async def _noop_refresh():
        return None

    monkeypatch.setattr(mod.route_engine, "_auto_refresh_if_stale",
                        _noop_refresh, raising=False)
    monkeypatch.setattr(mod.route_engine, "sibling_account_ids",
                        lambda cid, aid: [], raising=False)
    fake_cd = cooldown or _FakeCooldown()
    import gateway.cooldown as cooldown_mod
    monkeypatch.setattr(cooldown_mod, "cooldown_manager", fake_cd)
    return fake_cd


def _choice_body(**overrides):
    body = {
        "model": "sensenova-decision",
        "state": "上周买的耳机还没到。先帮我查一下到哪里了。",
        "questions": {
            "intent": {
                "type": "choice",
                "instructions": "判断用户意图",
                "criteria": {"logistics": "查询物流", "refund": "申请退款"},
            }
        },
    }
    body.update(overrides)
    return body


def _box_body(png_b64="iVBORw0KGgo="):
    return {
        "model": "sensenova-decision",
        "state": "Look at <asset:img_0>",
        "assets": {"img_0": {"type": "image", "format": "png",
                             "data_base64": png_b64}},
        "questions": {"red": {"type": "box", "instructions": "红色方块"}},
    }


def _mock_upstream(monkeypatch, handler):
    """patch httpx.AsyncClient 注入 MockTransport; 返回 calls 列表"""
    import httpx
    calls = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        calls.append({
            "url": str(request.url),
            "headers": dict(request.headers),
            "content": request.content,
        })
        return handler(request)

    transport = httpx.MockTransport(wrapped)
    original = httpx.AsyncClient

    def patched(*args, **kwargs):
        kwargs["transport"] = transport
        return original(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", patched)
    return calls


def _ok_answer():
    return {
        "model": "sensenova-decision",
        "answers": {
            "intent": {
                "type": "choice", "choice": "logistics",
                "confidence": 0.99,
                "probabilities": {"logistics": 0.995, "refund": 0.005},
            }
        },
        "usage": {"input_tokens": 220, "output_tokens": 0},
    }


# ============================================================
# Part 1: validate_request 单测
# ============================================================

class TestValidateRequest:
    def _v(self, body, files_meta=None):
        from gateway.systemone import validate_request
        return validate_request(body, files_meta=files_meta)

    def test_valid_choice(self):
        assert self._v(_choice_body()) is None

    def test_valid_score_and_noul_and_box(self):
        assert self._v({
            "model": "sensenova-decision", "state": "回答文本",
            "questions": {"quality": {
                "type": "score", "instructions": "评分",
                "criteria": ["差", "一般", "好"],
            }},
        }) is None
        assert self._v({
            "model": "sensenova-decision", "state": "会议通知",
            "questions": {"supported": {
                "type": "noul", "instructions": "陈述是否成立",
                "criteria": {"true": "支持", "false": "不支持"},
            }},
        }) is None
        assert self._v(_box_body()) is None

    def test_model_optional_and_other_rejected(self):
        body = _choice_body()
        body.pop("model")
        assert self._v(body) is None
        err = self._v(_choice_body(model="gpt-4o"))
        assert err and "only 'sensenova-decision'" in err

    def test_state_required_and_typed(self):
        body = _choice_body()
        body.pop("state")
        assert "state is required" in self._v(body)
        assert self._v(_choice_body(state=123)) is not None
        assert self._v(_choice_body(state={"order_id": "A1"})) is None
        assert self._v(_choice_body(state=[{"role": "user", "text": "hi"}])) is None

    def test_questions_required(self):
        assert self._v(_choice_body(questions={})) is not None
        assert self._v(_choice_body(questions=[])) is not None

    def test_temporal_grounding_rejected(self):
        err = self._v({
            "model": "sensenova-decision", "state": "x",
            "questions": {"e": {"type": "temporal_grounding",
                                "instructions": "红色方块出现时刻"}},
        })
        assert err and "temporal_grounding" in err and "cloud API" in err

    def test_unknown_type_rejected(self):
        err = self._v({
            "model": "sensenova-decision", "state": "x",
            "questions": {"q": {"type": "sort", "instructions": "x"}},
        })
        assert err and "choice/score/noul/box" in err

    def test_choice_criteria_rules(self):
        # 数组形态上游 422 (2026-12-31 实测), 网关拒绝并提示用对象
        err = self._v(_choice_body(questions={"i": {
            "type": "choice", "instructions": "x",
            "criteria": ["a", "b"],
        }}))
        assert err and "object" in err
        # 1 个选项 / 256 个选项
        err = self._v(_choice_body(questions={"i": {
            "type": "choice", "instructions": "x",
            "criteria": {"only": "唯一"},
        }}))
        assert err and "2-255" in err
        err = self._v(_choice_body(questions={"i": {
            "type": "choice", "instructions": "x",
            "criteria": {f"o{i}": "c" for i in range(256)},
        }}))
        assert err and "2-255" in err
        # null 条件允许 (仅按选项名判断)
        assert self._v(_choice_body(questions={"i": {
            "type": "choice", "instructions": "x",
            "criteria": {"a": None, "b": "条件"},
        }})) is None

    def test_score_criteria_rules(self):
        assert "required" in self._v(_choice_body(questions={"q": {
            "type": "score", "instructions": "x",
        }}))
        assert self._v(_choice_body(questions={"q": {
            "type": "score", "instructions": "x",
            "criteria": {"0": "差", "1": "好"},
        }})) is not None
        assert "2-10" in self._v(_choice_body(questions={"q": {
            "type": "score", "instructions": "x", "criteria": ["唯一"],
        }}))
        assert "2-10" in self._v(_choice_body(questions={"q": {
            "type": "score", "instructions": "x",
            "criteria": [f"l{i}" for i in range(11)],
        }}))
        assert "strings" in self._v(_choice_body(questions={"q": {
            "type": "score", "instructions": "x", "criteria": ["a", 2],
        }}))

    def test_noul_criteria_must_pair(self):
        # 缺 false / 缺 true / 空串 → 拒绝 (上游实测 400)
        for crit in ({"true": "x"}, {"false": "y"},
                     {"true": "", "false": "y"}, {"true": "x", "false": None}):
            err = self._v(_choice_body(questions={"q": {
                "type": "noul", "instructions": "x", "criteria": crit,
            }}))
            assert err and "true" in err and "false" in err, crit
        # 无 criteria 允许
        assert self._v(_choice_body(questions={"q": {
            "type": "noul", "instructions": "x",
        }})) is None

    def test_box_requires_exactly_one_image(self):
        body = _box_body()
        body.pop("assets")
        assert "exactly 1 image" in self._v(body)
        body = _box_body()
        body["assets"]["img_1"] = {"type": "image", "format": "png",
                                   "data_base64": "iVBORw0KGgo="}
        assert "exactly 1 image" in self._v(body)

    def test_assets_rules(self, monkeypatch):
        # 5 张 → 超上限
        body = _box_body()
        body["assets"] = {f"a{i}": {"type": "image", "format": "png",
                                    "data_base64": "iVBORw0KGgo="}
                          for i in range(5)}
        assert "1-4" in self._v(body)
        # webp → 拒绝
        body = _box_body()
        body["assets"]["img_0"]["format"] = "webp"
        assert "png/jpg/jpeg" in self._v(body)
        # data URL 前缀 → 拒绝
        body = _box_body("data:image/png;base64,iVBORw0KGgo=")
        assert "data: URL prefix" in self._v(body)
        # 非法 base64 → 拒绝
        body = _box_body("!!!not-base64!!!")
        assert "valid base64" in self._v(body)
        # 缺 format (data_base64 形态) → 拒绝
        body = _box_body()
        body["assets"]["img_0"].pop("format")
        assert "format is required" in self._v(body)
        # 超 16MiB (缩小阈值测)
        import gateway.systemone as so
        monkeypatch.setattr(so, "MAX_IMAGE_BYTES", 8)
        body = _box_body(base64.b64encode(b"0123456789").decode())
        assert "exceeds 16 MiB" in self._v(body)

    def test_multipart_part_rules(self):
        # part 指向的文件不存在
        body = _box_body()
        body["assets"]["img_0"] = {"type": "image", "format": "png",
                                   "part": "image_0"}
        assert "no matching uploaded file" in self._v(body, files_meta={})
        assert self._v(body, files_meta={"image_0": 100}) is None
        # 文件超 16MiB
        assert "exceeds 16 MiB" in self._v(
            body, files_meta={"image_0": 16 * 1024 * 1024 + 1})

    def test_danger_zone_header_rule(self):
        from gateway.systemone import needs_danger_zone_header
        assert needs_danger_zone_header(_choice_body()) is False
        assert needs_danger_zone_header(_box_body()) is True
        body = _choice_body()
        body["assets"] = {"img_0": {"type": "image", "format": "png",
                                    "data_base64": "iVBORw0KGgo="}}
        assert needs_danger_zone_header(body) is True


# ============================================================
# Part 2: multipart 解析
# ============================================================

def _build_multipart(request_json, files, boundary="----testboundary"):
    parts = []
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"request\"\r\n"
        f"Content-Type: application/json\r\n\r\n{request_json}\r\n".encode()
    )
    for field, filename, data, ctype in files:
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; "
            f"name=\"{field}\"; filename=\"{filename}\"\r\n"
            f"Content-Type: {ctype}\r\n\r\n".encode() + data + b"\r\n"
        )
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def test_multipart_parse_roundtrip():
    from gateway.systemone import _parse_multipart_body
    png = bytes(range(256)) * 3
    body = _box_body()
    body["assets"]["img_0"] = {"type": "image", "format": "png", "part": "image_0"}
    raw, ct = _build_multipart(json.dumps(body),
                               [("image_0", "a.png", png, "image/png")])
    payload, file_parts, files_meta, err = _parse_multipart_body(raw, ct)
    assert err is None
    assert payload["questions"]["red"]["type"] == "box"
    assert files_meta == {"image_0": len(png)}
    assert file_parts[0][0] == "image_0" and file_parts[0][2] == png


def test_multipart_missing_request_field():
    from gateway.systemone import _parse_multipart_body
    raw, ct = _build_multipart("{}", [("image_0", "a.png", b"xx", "image/png")])
    raw2 = raw.replace(b'name="request"', b'name="other"')
    _, _, _, err = _parse_multipart_body(raw2, ct)
    assert err is not None and err.status_code == 400


# ============================================================
# Part 3: 网关端点 (TestClient + MockTransport)
# ============================================================

def _make_client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from gateway.middleware import RequestLoggingMiddleware
    from gateway.systemone import router as systemone_router
    from gateway.routes import router as gateway_router

    app = FastAPI()
    app.include_router(systemone_router)
    app.include_router(gateway_router)
    app.add_middleware(RequestLoggingMiddleware)
    return TestClient(app)


def _capture_logs(monkeypatch):
    """捕获 _write_usage_log / _write_transcript_log 调用 (异步 recorder)"""
    import gateway.systemone as so
    usage, transcripts = [], []

    async def _rec_usage(**kw):
        usage.append(kw)

    async def _rec_transcript(**kw):
        transcripts.append(kw)

    monkeypatch.setattr(so, "_write_usage_log", _rec_usage)
    monkeypatch.setattr(so, "_write_transcript_log", _rec_transcript)
    return usage, transcripts


def _wait_for(predicate, timeout=2.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


@pytest.fixture
def legacy_auth(monkeypatch):
    """middleware 走 legacy 单 key 分支 (不查 DB)"""
    import gateway.middleware as mw

    async def _lookup(token):
        return None

    monkeypatch.setattr(mw, "_lookup_api_key", _lookup)


def test_endpoint_choice_success(monkeypatch, legacy_auth):
    import gateway.systemone as so
    import httpx

    ch = _mk_channel()
    cd = _patch_engine(monkeypatch, so, [ch])
    calls = _mock_upstream(
        monkeypatch,
        lambda req: httpx.Response(200, json=_ok_answer()),
    )
    usage, transcripts = _capture_logs(monkeypatch)
    client = _make_client()

    body = _choice_body()
    body.pop("model")  # 默认补全
    resp = client.post("/v1/systemone", json=body,
                       headers={"Authorization": f"Bearer {LEGACY_KEY}"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["answers"]["intent"]["choice"] == "logistics"
    assert resp.headers["X-AIMC-Actual-Model"] == "sensenova-decision"
    assert resp.headers["X-AIMC-Actual-Channel"] == "sensenova_decision"

    assert len(calls) == 1
    assert calls[0]["url"] == (
        "https://token.sensenova.cn/sensenova-decision/v1/systemone")
    assert calls[0]["headers"]["authorization"] == f"Bearer {_FAKE_KEY_VALUE}"
    assert "sensenova-danger-zone-images" not in calls[0]["headers"]
    sent = json.loads(calls[0]["content"])
    assert sent["model"] == "sensenova-decision"

    assert cd.success == [ch["account_id"]] and not cd.failures
    assert _wait_for(lambda: len(usage) == 1)
    u = usage[0]
    assert u["model"] == "sensenova-decision"
    assert u["input_tokens"] == 220 and u["output_tokens"] == 0
    assert u["status_code"] == 200 and u["cost_estimate"] == 0.0
    assert u["channel_id"] == ch["id"] and u["account_id"] == ch["account_id"]
    assert u["error_type"] is None
    assert transcripts == []  # transcript_log_enabled=False


def test_endpoint_box_adds_danger_zone_header(monkeypatch, legacy_auth):
    import gateway.systemone as so
    import httpx

    ch = _mk_channel()
    _patch_engine(monkeypatch, so, [ch])
    calls = _mock_upstream(
        monkeypatch,
        lambda req: httpx.Response(200, json={
            "model": "sensenova-decision",
            "answers": {"red": {"type": "box",
                                "box": {"left": 0.5, "top": 0.3,
                                        "right": 0.8, "bottom": 0.6},
                                "confidence": 0.87}},
            "usage": {"input_tokens": 256, "output_tokens": 0},
        }),
    )
    client = _make_client()
    resp = client.post("/v1/systemone", json=_box_body(),
                       headers={"Authorization": f"Bearer {LEGACY_KEY}"})
    assert resp.status_code == 200, resp.text
    assert calls[0]["headers"]["sensenova-danger-zone-images"] == "true"
    sent = json.loads(calls[0]["content"])
    assert sent["assets"]["img_0"]["data_base64"] == "iVBORw0KGgo="


def test_endpoint_validation_error_does_not_hit_upstream(monkeypatch, legacy_auth):
    import gateway.systemone as so

    ch = _mk_channel()
    _patch_engine(monkeypatch, so, [ch])
    calls = _mock_upstream(monkeypatch, lambda req: None)  # 不应被调用
    client = _make_client()

    cases = [
        _choice_body(questions={"q": {"type": "temporal_grounding",
                                      "instructions": "x"}}),
        _choice_body(questions={"q": {"type": "choice", "instructions": "x",
                                      "criteria": ["a", "b"]}}),
        _choice_body(questions={"q": {"type": "noul", "instructions": "x",
                                      "criteria": {"true": "only"}}}),
        {k: v for k, v in _choice_body().items() if k != "state"},
    ]
    for body in cases:
        resp = client.post("/v1/systemone", json=body,
                           headers={"Authorization": f"Bearer {LEGACY_KEY}"})
        assert resp.status_code == 400, (resp.status_code, resp.text)
        assert resp.json()["error"]["type"] == "invalid_request_error"
    assert calls == []


def test_endpoint_body_too_large(monkeypatch, legacy_auth):
    import gateway.systemone as so

    ch = _mk_channel()
    _patch_engine(monkeypatch, so, [ch])
    calls = _mock_upstream(monkeypatch, lambda req: None)
    monkeypatch.setattr(so, "MAX_BODY_BYTES", 64)
    client = _make_client()
    resp = client.post("/v1/systemone", json=_choice_body(),
                       headers={"Authorization": f"Bearer {LEGACY_KEY}"})
    assert resp.status_code == 413
    assert resp.json()["error"]["code"] == "payload_too_large"
    assert calls == []


def test_endpoint_alias_decisions(monkeypatch, legacy_auth):
    import gateway.systemone as so
    import httpx

    ch = _mk_channel()
    _patch_engine(monkeypatch, so, [ch])
    _mock_upstream(monkeypatch, lambda req: httpx.Response(200, json=_ok_answer()))
    client = _make_client()
    resp = client.post("/v1/decisions", json=_choice_body(),
                       headers={"Authorization": f"Bearer {LEGACY_KEY}"})
    assert resp.status_code == 200


def test_endpoint_missing_auth_401(monkeypatch):
    import gateway.systemone as so

    ch = _mk_channel()
    _patch_engine(monkeypatch, so, [ch])
    _mock_upstream(monkeypatch, lambda req: None)
    client = _make_client()
    resp = client.post("/v1/systemone", json=_choice_body())
    assert resp.status_code == 401


def test_endpoint_whitelist_key_denied(monkeypatch):
    import gateway.middleware as mw
    import gateway.systemone as so

    ch = _mk_channel()
    _patch_engine(monkeypatch, so, [ch])
    calls = _mock_upstream(monkeypatch, lambda req: None)

    async def _lookup(token):
        return mw.ApiKeyInfo(user_id=5, username="general", is_admin=False,
                             key_id=12, allowed_groups=["tier:strong"])

    monkeypatch.setattr(mw, "_lookup_api_key", _lookup)
    client = _make_client()
    resp = client.post("/v1/systemone", json=_choice_body(),
                       headers={"Authorization": "Bearer aimc-whatever"})
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "key_group_not_allowed"
    assert calls == []


def test_endpoint_failover_on_429(monkeypatch, legacy_auth):
    import gateway.systemone as so
    import httpx

    ch1 = _mk_channel(id=9, account_id=21, account_name="sensenova_01", priority=5)
    ch2 = _mk_channel(id=9, account_id=22, account_name="lixiaoy", priority=5)
    cd = _patch_engine(monkeypatch, so, [ch1, ch2])

    seen = []

    def handler(req):
        seen.append(req)
        if len(seen) == 1:
            return httpx.Response(429, json={"detail": {
                "error_type": "rate_limit",
                "message": "resource pool rpm exhausted"}})
        return httpx.Response(200, json=_ok_answer())

    calls = _mock_upstream(monkeypatch, handler)
    usage, _ = _capture_logs(monkeypatch)
    client = _make_client()
    resp = client.post("/v1/systemone", json=_choice_body(),
                       headers={"Authorization": f"Bearer {LEGACY_KEY}"})
    assert resp.status_code == 200, resp.text
    assert len(calls) == 2
    assert [a for a, _ in cd.failures] == [ch1["account_id"]]
    assert cd.success == [ch2["account_id"]]
    assert _wait_for(lambda: len(usage) == 2)
    assert usage[0]["status_code"] == 429
    assert usage[0]["error_type"] == "rate_limited"
    assert usage[1]["status_code"] == 200


def test_endpoint_all_429_replays_last_response(monkeypatch, legacy_auth):
    import gateway.systemone as so
    import httpx

    ch1 = _mk_channel(account_id=21, priority=5)
    ch2 = _mk_channel(account_id=22, priority=5)
    _patch_engine(monkeypatch, so, [ch1, ch2])
    err_body = {"detail": {"error_type": "rate_limit",
                           "message": "resource pool tpm exhausted"}}
    calls = _mock_upstream(monkeypatch,
                           lambda req: httpx.Response(429, json=err_body))
    client = _make_client()
    resp = client.post("/v1/systemone", json=_choice_body(),
                       headers={"Authorization": f"Bearer {LEGACY_KEY}"})
    assert resp.status_code == 429
    assert resp.json() == err_body
    assert len(calls) == 2


def test_endpoint_client_error_passthrough_no_cooldown(monkeypatch, legacy_auth):
    import gateway.systemone as so
    import httpx

    ch1 = _mk_channel(account_id=21, priority=5)
    ch2 = _mk_channel(account_id=22, priority=5)
    cd = _patch_engine(monkeypatch, so, [ch1, ch2])
    err_body = {"detail": {"error_type": "api_usage_error",
                           "message": "Invalid request."}}
    calls = _mock_upstream(monkeypatch,
                           lambda req: httpx.Response(400, json=err_body))
    usage, _ = _capture_logs(monkeypatch)
    client = _make_client()
    resp = client.post("/v1/systemone", json=_choice_body(),
                       headers={"Authorization": f"Bearer {LEGACY_KEY}"})
    assert resp.status_code == 400
    assert resp.json() == err_body
    assert len(calls) == 1  # 不换道
    assert cd.failures == [] and cd.success == []
    assert _wait_for(lambda: len(usage) == 1)
    assert usage[0]["status_code"] == 400
    assert usage[0]["error_type"] == "client_error"
    assert usage[0]["error_code"] == "api_usage_error"


def test_endpoint_network_error_returns_502(monkeypatch, legacy_auth):
    import gateway.systemone as so
    import httpx

    ch1 = _mk_channel(account_id=21, priority=5)
    cd = _patch_engine(monkeypatch, so, [ch1])

    def handler(req):
        raise httpx.ConnectError("boom", request=req)

    _mock_upstream(monkeypatch, handler)
    client = _make_client()
    resp = client.post("/v1/systemone", json=_choice_body(),
                       headers={"Authorization": f"Bearer {LEGACY_KEY}"})
    assert resp.status_code == 502
    assert len(cd.failures) == 1
    assert cd.failures[0][1].category.value == "network_transient"


def test_endpoint_no_available_account_503(monkeypatch, legacy_auth):
    import gateway.systemone as so

    ch = _mk_channel(account_id=21)
    _patch_engine(monkeypatch, so, [ch], cooldown=_FakeCooldown(cooling={21}))
    _mock_upstream(monkeypatch, lambda req: None)
    client = _make_client()
    resp = client.post("/v1/systemone", json=_choice_body(),
                       headers={"Authorization": f"Bearer {LEGACY_KEY}"})
    assert resp.status_code == 503


def test_endpoint_multipart_box_forward(monkeypatch, legacy_auth):
    import gateway.systemone as so
    import httpx

    ch = _mk_channel()
    _patch_engine(monkeypatch, so, [ch])
    calls = _mock_upstream(
        monkeypatch,
        lambda req: httpx.Response(200, json={
            "model": "sensenova-decision",
            "answers": {"red": {"type": "box", "box": {
                "left": 0.5, "top": 0.3, "right": 0.8, "bottom": 0.6}}},
            "usage": {"input_tokens": 256, "output_tokens": 0},
        }),
    )
    body = _box_body()
    body["assets"]["img_0"] = {"type": "image", "format": "png", "part": "image_0"}
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    raw, ct = _build_multipart(json.dumps(body),
                               [("image_0", "a.png", png, "image/png")])
    client = _make_client()
    resp = client.post("/v1/systemone", content=raw,
                       headers={"Authorization": f"Bearer {LEGACY_KEY}",
                                "Content-Type": ct})
    assert resp.status_code == 200, resp.text
    assert calls[0]["headers"]["sensenova-danger-zone-images"] == "true"
    assert calls[0]["headers"]["content-type"].startswith("multipart/form-data")
    assert b'name="request"' in calls[0]["content"]
    assert b'name="image_0"' in calls[0]["content"]
    assert png in calls[0]["content"]


def test_endpoint_transcript_log_when_enabled(monkeypatch, legacy_auth):
    import gateway.systemone as so
    import httpx

    ch = _mk_channel()
    _patch_engine(monkeypatch, so, [ch])
    _mock_upstream(monkeypatch, lambda req: httpx.Response(200, json=_ok_answer()))
    usage, transcripts = _capture_logs(monkeypatch)
    monkeypatch.setattr(so.settings, "transcript_log_enabled", True)
    monkeypatch.setattr(so.settings, "transcript_log_max_body", 32)
    client = _make_client()
    resp = client.post("/v1/systemone", json=_choice_body(),
                       headers={"Authorization": f"Bearer {LEGACY_KEY}"})
    assert resp.status_code == 200
    assert _wait_for(lambda: len(transcripts) == 1)
    t = transcripts[0]
    assert t["model"] == "sensenova-decision"
    assert t["status_code"] == 200
    assert len(t["request_body"]) <= 32 and len(t["response_body"]) <= 32


def test_chat_endpoint_rejects_decision_model(monkeypatch, legacy_auth):
    import gateway.systemone as so

    ch = _mk_channel()
    _patch_engine(monkeypatch, so, [ch])
    calls = _mock_upstream(monkeypatch, lambda req: None)
    client = _make_client()
    resp = client.post("/v1/chat/completions", json={
        "model": "sensenova-decision",
        "messages": [{"role": "user", "content": "hi"}],
    }, headers={"Authorization": f"Bearer {LEGACY_KEY}"})
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "use_systemone_endpoint"
    assert calls == []


# ============================================================
# Part 4: 同步排除 (非 chat 模型)
# ============================================================

def test_is_chat_model_excludes_decision():
    from gateway.group_rules import is_chat_model, group_candidate_models
    assert is_chat_model("sensenova-decision") is False
    assert is_chat_model("sensenova-6.9-flash") is True

    grp = types.SimpleNamespace(group_id="tier:balanced", tier="T2",
                                capabilities=None, min_context=0,
                                require_vision=0)
    reg = types.SimpleNamespace(model_id="sensenova-decision", tier="T2",
                                modality="multimodal", capabilities=None,
                                context_length=4096, status="active")
    assert group_candidate_models(grp, [reg]) == []


def test_model_sync_skips_non_chat_model():
    from intelligence.model_sync import process_model_item
    from intelligence.parser import ModelIntelItem

    item = ModelIntelItem(
        model_id="sensenova-decision", family="sensenova",
        inferred_tier="T2", confidence=0.99,
        source_provider="sensenova",
    )
    result = asyncio.run(process_model_item(None, item))
    assert result.action == "noop"
    assert "非聊天" in result.reason


# ============================================================
# Part 5: error_classifier detail 包
# ============================================================

def test_classifier_detail_dict_envelope():
    from gateway.error_classifier import classify, ErrorCategory
    info = classify(400, json.dumps({"detail": {
        "error_type": "api_usage_error",
        "message": "Images are experimental. Send the header ..."}}))
    assert info.category == ErrorCategory.CLIENT_ERROR
    assert info.error_code == "api_usage_error"
    assert "Images are experimental" in info.error_msg


def test_classifier_detail_list_envelope():
    from gateway.error_classifier import classify, ErrorCategory
    info = classify(422, json.dumps({"detail": [
        {"loc": ["body", "state"], "msg": "Field required", "type": "missing"}]}))
    assert info.category == ErrorCategory.CLIENT_ERROR
    assert "state" in info.error_msg and "Field required" in info.error_msg


# ============================================================
# Part 6: 迁移脚本 (幂等)
# ============================================================

def _seed_source_db(db_path):
    import sqlite3
    from sqlalchemy import create_engine
    from db.models import Base

    eng = create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(eng)
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO channels (id, name, provider, base_url, status, priority, "
        "provider_type, billing_mode, created_at, updated_at) "
        "VALUES (5, 'sensenova_official', 'sensenova', "
        "'https://token.sensenova.cn/v1', 'active', 5, 'official', 'free', "
        "datetime('now','localtime'), datetime('now','localtime'))"
    )
    for aid, name, ct in ((5, "sensenova_01", b"cipher-1"),
                          (7, "lixiaoy", b"cipher-2")):
        conn.execute(
            "INSERT INTO accounts (id, channel_id, account_name, api_key, "
            "api_key_ciphertext, status, quota_total, quota_used, "
            "encryption_version, quota_plan, notes, created_at, updated_at) "
            "VALUES (?, 5, ?, '', ?, 'active', NULL, 0, 1, ?, ?, "
            "datetime('now','localtime'), datetime('now','localtime'))",
            (aid, name, ct, "free_trial" if aid == 5 else None,
             "公测免费期" if aid == 7 else None),
        )
    conn.commit()
    conn.close()
    eng.dispose()


def test_migration_idempotent(tmp_path):
    import sqlite3
    import importlib.util

    mig_path = (ROOT / "db" / "migrations" /
                "2026_12_31_v6x_sensenova_decision.py")
    spec = importlib.util.spec_from_file_location("mig_decision", mig_path)
    mig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mig)

    db_path = str(tmp_path / "aimc.db")
    _seed_source_db(db_path)
    conn = sqlite3.connect(db_path)

    # dry-run 不落库
    plan0 = mig.run(conn, apply=False)
    assert plan0["channel_added"] and plan0["registry_added"]
    assert plan0["price_added"]
    assert plan0["accounts_added"] == ["sensenova_01", "lixiaoy"]
    assert conn.execute(
        "SELECT COUNT(*) FROM channels WHERE name='sensenova_decision'"
    ).fetchone()[0] == 0

    # apply
    conn.execute("BEGIN")
    plan1 = mig.run(conn, apply=True)
    conn.execute("COMMIT")
    assert plan1["channel_added"]

    ch = conn.execute(
        "SELECT id, provider, api_base, priority, billing_mode FROM channels "
        "WHERE name='sensenova_decision'").fetchone()
    assert ch[1] == "sensenova"
    assert ch[2] == "https://token.sensenova.cn/sensenova-decision/v1"
    assert ch[3] == 5 and ch[4] == "subscription"

    accts = conn.execute(
        "SELECT account_name, api_key_ciphertext, status, notes FROM accounts "
        "WHERE channel_id=? ORDER BY account_name", (ch[0],)).fetchall()
    assert [a[0] for a in accts] == ["lixiaoy", "sensenova_01"]
    assert dict((a[0], a[1]) for a in accts) == {
        "lixiaoy": b"cipher-2", "sensenova_01": b"cipher-1"}
    assert all(a[2] == "active" for a in accts)
    assert all("decision 渠道复用" in (a[3] or "") for a in accts)

    reg = conn.execute(
        "SELECT family, tier, modality, status FROM model_registry "
        "WHERE model_id='sensenova-decision'").fetchone()
    assert tuple(reg) == ("sensenova", "T2", "multimodal", "active")

    ps = conn.execute(
        "SELECT input_price, output_price, raw_model_id FROM price_snapshots "
        "WHERE channel_id=? AND model='sensenova-decision'", (ch[0],)).fetchone()
    assert tuple(ps) == (0.0, 0.0, "sensenova-decision")

    # 再跑一次: 幂等
    plan2 = mig.run(conn, apply=True)
    assert not plan2["channel_added"]
    assert plan2["accounts_added"] == []
    assert not plan2["registry_added"] and not plan2["price_added"]
    assert conn.execute(
        "SELECT COUNT(*) FROM accounts WHERE channel_id=?", (ch[0],)
    ).fetchone()[0] == 2
    conn.close()
