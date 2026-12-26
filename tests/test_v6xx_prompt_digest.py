"""提示词摘要 (prompt_digest, 2026-12-26) 单测.

覆盖:
- 人类 user 消息识别 (跳过 <system-reminder> 注入块 / tool 结果)
- 非流式 JSON 响应提取 (content/reasoning/tool_calls/finish_reason/usage)
- SSE 流式响应提取 (OpenAI choices.delta + Anthropic content_block_delta)
- 超长内容截断 + 摘要恒为合法 JSON + 体积上界
- RequestTranscript 列 + schema_align _ALIGN_DDL 登记
"""

from __future__ import annotations

import json

from gateway.proxy import (
    DIGEST_HUMAN_CAP,
    DIGEST_REASON_CAP,
    DIGEST_RESP_CAP,
    _prompt_digest,
)


def _body(messages, tools=None, stream=False):
    d = {"model": "deepseek-flash", "messages": messages, "stream": stream}
    if tools:
        d["tools"] = tools
    return json.dumps(d, ensure_ascii=False).encode("utf-8")


def test_human_user_detection_skips_system_reminder():
    messages = [
        {"role": "system", "content": "You are ZCode."},
        {"role": "user", "content": "<system-reminder> Result of calling Read tool: ..."},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function",
                                                             "function": {"name": "Read", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "file body"},
        {"role": "user", "content": "现在开始做 A 任务"},
        {"role": "assistant", "content": "好的，先做第一步"},
    ]
    digest = json.loads(_prompt_digest(_body(messages, tools=[{"type": "function"}]),
                                       b'{"choices":[{"message":{"content":"ok"},"finish_reason":"stop"}]}'))
    req = digest["request"]
    assert req["n_messages"] == 6
    assert req["n_human_user"] == 1
    assert len(req["human_users"]) == 1
    assert req["human_users"][0]["text"] == "现在开始做 A 任务"
    assert req["human_users"][0]["idx"] == 4
    assert req["last_assistant_text"] == "好的，先做第一步"
    assert req["n_tool"] == 1
    assert req["n_tool_calls"] == 1
    assert req["n_tools_defined"] == 1
    assert req["system_head"].startswith("You are ZCode.")


def test_human_users_keep_last_two():
    messages = [{"role": "user", "content": f"q{i}"} for i in range(5)]
    digest = json.loads(_prompt_digest(_body(messages), None))
    hs = digest["request"]["human_users"]
    assert [h["text"] for h in hs] == ["q3", "q4"]
    assert digest["request"]["n_human_user"] == 5


def test_json_response_digest():
    resp = json.dumps({
        "model": "deepseek-flash",
        "choices": [{
            "message": {"content": "最终答案", "reasoning_content": "思考过程",
                        "tool_calls": [{"function": {"name": "Bash"}}]},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 10, "completion_tokens": 20},
    }).encode("utf-8")
    digest = json.loads(_prompt_digest(_body([{"role": "user", "content": "hi"}]), resp))
    r = digest["response"]
    assert r["kind"] == "json"
    assert r["model"] == "deepseek-flash"
    assert r["content"] == "最终答案"
    assert r["reasoning"] == "思考过程"
    assert r["tool_calls"] == ["Bash"]
    assert r["finish_reason"] == "stop"
    assert r["usage"]["completion_tokens"] == 20


def test_sse_response_digest_openai():
    chunks = [
        {"model": "glm-5.4", "choices": [{"delta": {"reasoning_content": "先想"}}]},
        {"choices": [{"delta": {"reasoning_content": "再想"}}]},
        {"choices": [{"delta": {"content": "答案"}}]},
        {"choices": [{"delta": {"content": "完成"}, "finish_reason": "stop"}],
         "usage": {"prompt_tokens": 5, "completion_tokens": 7}},
    ]
    sse = "".join(f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    digest = json.loads(_prompt_digest(_body([{"role": "user", "content": "hi"}], stream=True),
                                       sse.encode("utf-8")))
    r = digest["response"]
    assert r["kind"] == "sse"
    assert r["model"] == "glm-5.4"
    assert r["content"] == "答案完成"
    assert r["reasoning"] == "先想再想"
    assert r["finish_reason"] == "stop"
    assert r["usage"]["completion_tokens"] == 7
    assert digest["request"]["stream"] is True


def test_sse_response_digest_anthropic():
    events = [
        {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "推理"}},
        {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "正文"}},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 3}},
    ]
    sse = "".join(f"data: {json.dumps(e, ensure_ascii=False)}\n\n" for e in events)
    digest = json.loads(_prompt_digest(_body([{"role": "user", "content": "hi"}], stream=True),
                                       sse.encode("utf-8")))
    r = digest["response"]
    assert r["kind"] == "sse"
    assert r["content"] == "正文"
    assert r["reasoning"] == "推理"
    assert r["finish_reason"] == "end_turn"
    assert r["usage"]["output_tokens"] == 3


def test_caps_and_valid_json_under_oversize():
    messages = [
        {"role": "user", "content": "A" * 50000},
        {"role": "assistant", "content": "B" * 50000},
        {"role": "user", "content": "C" * 50000},
    ]
    resp = json.dumps({"choices": [{"message": {"content": "R" * 90000,
                                               "reasoning_content": "T" * 90000},
                                    "finish_reason": "stop"}]}).encode("utf-8")
    raw = _prompt_digest(_body(messages), resp)
    assert len(raw) < 24000  # 紧凑上界 — 不切 JSON 字符串, 恒可解析
    digest = json.loads(raw)
    hs = digest["request"]["human_users"]
    assert all(len(h["text"]) == DIGEST_HUMAN_CAP for h in hs)
    assert len(digest["request"]["last_assistant_text"]) == DIGEST_HUMAN_CAP
    assert len(digest["response"]["content"]) == DIGEST_RESP_CAP
    assert len(digest["response"]["reasoning"]) == DIGEST_REASON_CAP
    assert digest["response"]["content_len"] == 90000
    assert digest["response"]["reasoning_len"] == 90000


def test_truncated_request_body_returns_empty_digest():
    assert _prompt_digest(b'{"messages":[{"role":"user","content":"abc', b"") == ""
    assert _prompt_digest(b"not json", b"") == ""


def test_orm_column_and_schema_align_registered():
    from db.models import RequestTranscript
    from db.schema_align import _ALIGN_DDL
    assert hasattr(RequestTranscript, "prompt_digest")
    assert any("request_transcripts" in k and "prompt_digest" in k for k in _ALIGN_DDL)
