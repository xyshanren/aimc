"""渠道怪癖 (channel quirks) 注册表 — C3 (2027-01-01)

背景: 每个上游渠道的怪癖 (400 兜底清洗 / 参数剥离 / 请求头特判 / base_url 覆盖)
过去是在 gateway/proxy.py 里逐个 `if channel.get("xxx"): ...` 打补丁, 散落在
forward_request 各处, 加一个怪癖要改 proxy 多个位置。

现在收敛为一张声明式表 QUIRKS (有序):

  stage=param    drop_params                顶层参数 deny-list 剥离 (ALWAYS_KEEP_PARAMS 永留)
  stage=body     requires_reasoning_echo    DeepSeek 官方: 补齐缺失的 reasoning_content
  stage=body     sanitize_tool_history      MiniMax 2013 / ModelScope: 清洗 tool_call/tool_result 配对
  stage=body     sanitize_message_reasoning sensenova: 删除与 reasoning_content 并存的 assistant.reasoning
  stage=header   provider_type:local        vllm 等本地模型: 跳过 Authorization 头
  stage=base_url provider:sensenova         base_url 可由 SENSENOVA_BASE_URL env 覆盖

proxy 只调四个入口 (不再逐个 if):
  apply_param_quirks(body, channel)   -> (body, dropped_params)   # thinking 处理之后, model 改写之前
  apply_body_quirks(body, channel)    -> (body, applied_keys)     # model 改写之后 (表内顺序)
  apply_header_quirks(headers, channel) -> headers
  resolve_base_url(channel)           -> str                      # 含 base_url 怪癖

新增怪癖步骤:
  1) db/models.py Channel 加同名列 (默认 0) + db/schema_align.py 登记
  2) 本文件写实现函数 + QUIRKS 加一条 (注意 body 顺序: 表内先后即执行先后)
  3) gateway/router.py 的渠道 dict 透传该列
  4) tests/test_channel_quirks.py 补用例

可观测: quirk_catalog() / active_quirks(channel) — 看板 GET /api/channels 每行带 quirks 列表。
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from typing import Callable, Optional

logger = logging.getLogger(__name__)

# P2-B (2026-08-20): drop_params 不会剥离这些字段 (无论 channel 怎么配置)
# messages = 请求内容, model = 路由必需, stream = 传输模式
ALWAYS_KEEP_PARAMS = frozenset({"messages", "model", "stream"})


# ============================================================
# 实现函数 (原 proxy.py 内联函数, C3 迁入本模块; proxy 仍 re-export 旧名)
# ============================================================

def _fill_reasoning_content(body: bytes) -> bytes:
    """V6.5: 补齐缺失的 reasoning_content 占位 (DeepSeek 官方 thinking 回传要求)

    DeepSeek 官方在带 tools 的请求里要求历史**每一轮** assistant 都带
    reasoning_content, 混合历史 (部分有 rc, 部分没有, e.g. 跨渠道会话) 会被上游
    400 (retryable=false, 整轮失败). 当某渠道 requires_reasoning_echo=1 时,
    proxy 转发前对缺 rc 的 assistant 补空串占位, 统一历史形态避免 400.

    只在"历史混合"时补: 全有 rc 或全无 rc 都不改 (全无 rc 上游也能接受).
    空串占位已实测 (2026-09-16) DeepSeek 返回 200, 且不注入假文本污染上下文.
    """
    try:
        body_dict = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return body
    msgs = body_dict.get("messages")
    if not msgs:
        return body
    assistants = [m for m in msgs if m.get("role") == "assistant"]
    if not assistants:
        return body
    has_any = any(isinstance(m.get("reasoning_content"), str) for m in assistants)
    missing = [m for m in assistants if "reasoning_content" not in m]
    if not has_any or not missing:
        return body
    for m in missing:
        m["reasoning_content"] = ""
    logger.info(f"[V6.5 reasoning 补齐] 为 {len(missing)} 条缺失 reasoning_content 的 assistant 补占位")
    return json.dumps(body_dict, ensure_ascii=False).encode("utf-8")


def _tool_content_text(content) -> str:
    """V6.x: tool 消息 content → 纯文本 (孤儿转换时保留信息)"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, dict):
                if isinstance(p.get("text"), str):
                    parts.append(p["text"])
                else:
                    parts.append(json.dumps(p, ensure_ascii=False)[:120])
            else:
                parts.append(str(p)[:120])
        return " ".join(parts)
    return str(content)[:200]


def _sanitize_tool_history(body: bytes) -> bytes:
    """V6.x (2026-10-23): 清洗 tool 历史配对 (MiniMax 2013 兜底, 同 reasoning echo 模式)

    MiniMax 与 DeepSeek 官方都对 tool_call/tool_result 配对做严格校验, 破坏形态
    实测全部 400 (两渠道生产账号直探复现, 2026-10-23/27):
    - 孤儿: tool 消息的 tool_call_id 匹配不到前置 assistant tool_calls
      (MiniMax 2013 "tool call id is invalid"; DeepSeek 拒绝)
    - 错位: tool 结果被其他消息与 assistant(tool_calls) 隔开
      (MiniMax 2013 "tool call result does not follow tool call",
       文案与生产 4 天 67 例一字不差)
    - 缺失: 并行 tool_calls 只回传了部分结果 / 完全没有结果
      (MiniMax 2013 同错位文案; DeepSeek "must be followed by tool messages
       responding to each tool_call_id" — ch1 生产 8 天 654 例, 付费白烧)
    - 空 assistant: content 与 tool_calls 双缺
      (DeepSeek "Invalid assistant message: content or tool_calls must be set",
       ch1 生产 3 例)
    - 带 tool_calls 的 assistant content=None
      (ModelScope Pydantic 严格校验拒收 null: "20 validation errors ...
       'content', 'str' ... 'input': None", 生产 2026-10-29 实录)
    跨模型会话 (组内 failover 混历史) / harness 裁剪历史都可能产生上述形态,
    宽松渠道 (glm 等) 不校验, 只有落到严格渠道时爆 400。渠道
    sanitize_tool_history=1 时转发前归一化:
    - 匹配的 tool 结果紧贴 assistant 重排 (错位归位)
    - 缺失的 tool_call 补 "[tool result unavailable]" 合成结果
    - 孤儿 tool 消息转 user 文本 (保留信息)
    - assistant content=None 一律补 content="" 空串
      (带/不带 tool_calls 两种形态; OpenAI 规范允许 null, ModelScope 要求字符串)
    输出形态 (含连续 user 消息) 已直探 MiniMax 与 DeepSeek 上游实测 200;
    干净历史原样返回 (零拷贝)。

    同族先例: DeepSeek reasoning_content 回传 400 (V6.5 requires_reasoning_echo)。
    """
    try:
        body_dict = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return body
    msgs = body_dict.get("messages")
    if not msgs or not isinstance(msgs, list):
        return body
    # 预检: 无 tool 消息、无 assistant(tool_calls) 且无空 assistant 则无可修项
    has_call = any(
        isinstance(m, dict) and m.get("role") == "assistant" and m.get("tool_calls")
        for m in msgs
    )
    has_result = any(
        isinstance(m, dict) and m.get("role") == "tool" for m in msgs
    )
    has_empty_asst = any(
        isinstance(m, dict) and m.get("role") == "assistant"
        and not m.get("tool_calls") and m.get("content") is None
        for m in msgs
    )
    if not has_call and not has_result and not has_empty_asst:
        return body

    out = []
    pending = []   # 待回传的 tool_call id (按 assistant 内顺序)
    held = []      # pending 未决期间挂起的非 tool 消息 (结果归位后回放)
    changed = False

    def _close_pending():
        nonlocal changed
        if pending:
            for tid in pending:
                out.append({"role": "tool", "tool_call_id": tid,
                            "content": "[tool result unavailable]"})
            changed = True
        out.extend(held)
        held.clear()
        del pending[:]

    for m in msgs:
        if not isinstance(m, dict):
            out.append(m)
            continue
        role = m.get("role")
        if role == "assistant" and m.get("tool_calls"):
            _close_pending()
            if m.get("content") is None:
                # 带 tool_calls 但 content=None: ModelScope 等严格校验渠道要求
                # content 为字符串 (OpenAI 规范允许 null), 补空串不影响语义
                fixed = dict(m)
                fixed["content"] = ""
                out.append(fixed)
                changed = True
            else:
                out.append(m)
            pending.extend(
                tc.get("id") for tc in m["tool_calls"]
                if isinstance(tc, dict) and tc.get("id")
            )
        elif role == "assistant" and m.get("content") is None:
            # 空 assistant (content 与 tool_calls 双缺): 补空串
            # (DeepSeek "content or tool_calls must be set"; 已探 200)
            # V6.x fix (2026-10-31): 补位后走 held 挂起逻辑而非直挂 out —
            # 直挂 out 会把空 assistant 插在 assistant(tool_calls) 与其 tool
            # 结果之间, 破坏紧邻校验 (生产实录: deepseek_official 67 例 400,
            # 输出骨架 a~tc → assi → t, "insufficient tool messages")。
            fixed = dict(m)
            fixed["content"] = ""
            if pending or held:
                held.append(fixed)
            else:
                out.append(fixed)
            changed = True
        elif role == "tool":
            tid = m.get("tool_call_id")
            if pending and tid in pending:
                out.append(m)
                pending.remove(tid)
            else:
                # 孤儿结果: 转 user 文本保留信息; pending 未决时挂起,
                # 让合成结果先紧贴 assistant 落位
                conv = {
                    "role": "user",
                    "content": f"[Tool Result {tid}] {_tool_content_text(m.get('content'))}",
                }
                if pending or held:
                    held.append(conv)
                else:
                    out.append(conv)
                changed = True
        else:
            if pending or held:
                if pending:
                    # 挂起消息跨过待回传结果 = 重排, 必须置 changed
                    changed = True
                held.append(m)
            else:
                out.append(m)
    _close_pending()

    if not changed:
        return body
    logger.info(
        f"[V6.x tool 历史清洗] {len(msgs)} → {len(out)} 条消息 "
        f"(孤儿转 user / 缺失补位 / 错位归位 / 空 assistant 补 content), 强校验渠道兜底"
    )
    body_dict["messages"] = out
    return json.dumps(body_dict, ensure_ascii=False).encode("utf-8")


def _sanitize_message_reasoning(body: bytes) -> bytes:
    """V6.x (2026-12-31): sensenova assistant 双 reasoning 字段 400 兜底

    生产实录 (2026-12-31): sensenova-6.9-flash 收到 assistant 历史里同时带
    reasoning 与 reasoning_content 时返 400 "inference request is invalid"。
    双账号直探复现 (ops-machines/sensenova-probe-20261231/sensenova_400_probe.py):
    - 只有 reasoning_content → 200
    - 只有 reasoning → 200
    - 两者并存 → 400 (与值是否相同无关)
    Hermes agent (A2A peer, key_id=1) 的会话历史正是双字段形态 (ZCode 等
    只发 content 的不受影响), 首轮无历史时 200, 第二轮起整轮 400。
    渠道置 sanitize_message_reasoning=1 时: 并存的 assistant.reasoning
    删除 (保留 reasoning_content, 上游实测 200)。无变更原样返回 (零拷贝)。

    同族先例: sanitize_tool_history (MiniMax 2013 兜底) / requires_reasoning_echo。
    """
    try:
        body_dict = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return body
    msgs = body_dict.get("messages")
    if not msgs or not isinstance(msgs, list):
        return body
    changed = 0
    out = []
    for m in msgs:
        if (isinstance(m, dict) and m.get("role") == "assistant"
                and "reasoning" in m and "reasoning_content" in m):
            out.append({k: v for k, v in m.items() if k != "reasoning"})
            changed += 1
        else:
            out.append(m)
    if not changed:
        return body
    logger.info(
        f"[V6.x message reasoning 去重] 删除 {changed} 条 assistant 的 reasoning 字段 "
        f"(与 reasoning_content 并存, sensenova 400 兜底)"
    )
    body_dict["messages"] = out
    return json.dumps(body_dict, ensure_ascii=False).encode("utf-8")


def _parse_drop_params(raw) -> list:
    """P2-B: 解析 channel.drop_params 为 list[str]

    支持两种输入:
    - JSON list string: '["reasoning_effort","max_tokens"]' → ["reasoning_effort", "max_tokens"]
    - 逗号分隔 string: "reasoning_effort,max_tokens" → ["reasoning_effort", "max_tokens"]
      (dashboard 输入框用逗号分隔更方便)
    """
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(k).strip() for k in raw if str(k).strip()]
    if isinstance(raw, str):
        raw = raw.strip()
        if not raw:
            return []
        # 尝试 JSON 解析 (ORM 存的格式)
        if raw.startswith("["):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    return [str(k).strip() for k in parsed if str(k).strip()]
            except (json.JSONDecodeError, TypeError):
                pass
        # 逗号分隔 (dashboard 表单输入)
        return [k.strip() for k in raw.split(",") if k.strip()]
    return []


def _drop_params(body: bytes, channel: dict) -> tuple:
    """P2-B: 按 channel.drop_params 配置剥离不支持的上游参数 (deny-list)

    在 thinking strip 之后调用, 只过滤 body 顶层 key.
    ALWAYS_KEEP_PARAMS (messages/model/stream) 永远保留.

    Returns: (new_body, dropped_param_names)
    """
    raw = channel.get("drop_params")
    if not raw:
        return body, []
    drop_list = _parse_drop_params(raw)
    if not drop_list:
        return body, []

    try:
        body_dict = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return body, []

    dropped = [k for k in drop_list if k in body_dict and k not in ALWAYS_KEEP_PARAMS]
    if not dropped:
        return body, []

    for k in dropped:
        del body_dict[k]
    new_body = json.dumps(body_dict, ensure_ascii=False).encode("utf-8")
    return new_body, dropped


def _header_drop_authorization(headers: dict, channel: dict) -> dict:
    """本地模型 (vllm 等) 跳过 Authorization 头

    - Ollama 完全忽略 Authorization, 多发一个 header 也不影响
    - vllm 严格: 多余的 "Bearer no-key-required" 可能被当作无效 token 拒绝
    - LM Studio: 同 Ollama, 容忍
    """
    if "Authorization" not in headers:
        return headers
    return {k: v for k, v in headers.items() if k != "Authorization"}


def _base_url_env_override(channel: dict, url: str) -> str:
    """sensenova 渠道: base_url 可由 SENSENOVA_BASE_URL env 覆盖 (P1-12 遗留特判)"""
    env_override = os.getenv("SENSENOVA_BASE_URL", "").strip().rstrip("/")
    if env_override and env_override != url:
        return env_override
    return url


# ============================================================
# 注册表
# ============================================================

@dataclass(frozen=True)
class Quirk:
    """一条渠道怪癖声明

    - key: 渠道 dict 键名 (同 DB 列名); provider:* 形态表示按 provider/provider_type 匹配
    - stage: "param" | "body" | "header" | "base_url"
    - label: 中文说明 (看板/文档)
    - apply: param → (body, channel) -> (body, dropped[list])
             body  → (body) -> body
             header→ (headers, channel) -> headers
             base_url → (channel, url) -> url
    - enabled: 自定义启用判定; None = bool(channel.get(key))
    """
    key: str
    stage: str
    label: str
    apply: Callable
    enabled: Optional[Callable[[dict], bool]] = None

    def is_enabled(self, channel: dict) -> bool:
        if self.enabled is not None:
            return bool(self.enabled(channel))
        return bool(channel.get(self.key))


QUIRKS: tuple[Quirk, ...] = (
    Quirk(
        key="drop_params",
        stage="param",
        label="按渠道剥离不支持的上游顶层参数 (deny-list; messages/model/stream 永留)",
        apply=_drop_params,
    ),
    Quirk(
        key="requires_reasoning_echo",
        stage="body",
        label="补齐缺失的 reasoning_content 占位 (DeepSeek 官方 thinking 回传要求)",
        apply=_fill_reasoning_content,
    ),
    Quirk(
        key="sanitize_tool_history",
        stage="body",
        label="清洗 tool_call/tool_result 配对 (MiniMax 2013 / ModelScope 严格校验兜底)",
        apply=_sanitize_tool_history,
    ),
    Quirk(
        key="sanitize_message_reasoning",
        stage="body",
        label="删除与 reasoning_content 并存的 assistant.reasoning (sensenova 双字段 400 兜底)",
        apply=_sanitize_message_reasoning,
    ),
    Quirk(
        key="provider_type:local",
        stage="header",
        label="本地模型 (vllm 等) 跳过 Authorization 请求头",
        apply=_header_drop_authorization,
        enabled=lambda ch: ch.get("provider_type") == "local",
    ),
    Quirk(
        key="provider:sensenova",
        stage="base_url",
        label="sensenova base_url 可由 SENSENOVA_BASE_URL env 覆盖",
        apply=_base_url_env_override,
        enabled=lambda ch: ch.get("provider") == "sensenova",
    ),
)


# ============================================================
# proxy 入口 (四个阶段)
# ============================================================

def apply_param_quirks(body: bytes, channel: dict) -> tuple:
    """stage=param: 返回 (new_body, dropped_param_names)"""
    out = body
    dropped: list = []
    for q in QUIRKS:
        if q.stage != "param" or not q.is_enabled(channel):
            continue
        out, d = q.apply(out, channel)
        if d:
            dropped.extend(d)
    return out, dropped


def apply_body_quirks(body: bytes, channel: dict) -> tuple:
    """stage=body: 按表内顺序执行, 返回 (new_body, applied_keys)"""
    out = body
    applied: list = []
    for q in QUIRKS:
        if q.stage != "body" or not q.is_enabled(channel):
            continue
        new = q.apply(out)
        if new is not out:
            applied.append(q.key)
        out = new
    return out, applied


def apply_header_quirks(headers: dict, channel: dict) -> dict:
    """stage=header: 返回新 headers (无怪癖命中时原对象返回)"""
    out = headers
    for q in QUIRKS:
        if q.stage == "header" and q.is_enabled(channel):
            out = q.apply(out, channel)
    return out


def resolve_base_url(channel: dict) -> str:
    """解析渠道实际 base_url: db.api_base ?? base_url 怪癖 (sensenova env) ?? db.base_url"""
    api_base = (channel.get("api_base") or "").strip()
    if api_base:
        return api_base.rstrip("/")
    url = (channel.get("base_url") or "").rstrip("/")
    for q in QUIRKS:
        if q.stage == "base_url" and q.is_enabled(channel):
            url = q.apply(channel, url)
    return url


# ============================================================
# 可观测
# ============================================================

def quirk_catalog() -> list:
    """全部怪癖元数据 (看板/文档/自检用)"""
    return [{"key": q.key, "stage": q.stage, "label": q.label} for q in QUIRKS]


def active_quirks(channel: dict) -> list:
    """该渠道当前生效的怪癖 key 列表 (按表内顺序)"""
    return [q.key for q in QUIRKS if q.is_enabled(channel)]
