"""核心代理转发逻辑

关键原则：原样透传字节给客户端。
- 流式请求：使用 aiter_raw() 返回原始字节流
  P0-1 (2026-08-19): 透传的同时用滑动缓冲累积字节, 在流结束时
  扫描末尾 chunk 提取 usage (OpenAI 末尾 usage chunk / Anthropic message_delta),
  调用 _schedule_usage_log 记录, 不改变发给客户端的字节。
- 非流式请求：直接返回上游 JSON 响应
"""

# V4.6.4: 剥离请求里的 thinking 相关字段 (个人项目偏好 agent loop 更快)
# 默认上游 (minimax-m2.7) 即使不传 enable_thinking 也输出 thinking, 吃 token + 加延迟
# proxy 层在转发前主动剥离这些字段
# 2026-12-09: 补 "reasoning" (OpenAI Responses / ZCode 顶层 reasoning: {effort: ...})
THINKING_FIELDS_TO_STRIP = (
    "thinking",
    "enable_thinking",
    "reasoning_effort",
    "reasoning",
    "extended_thinking",
)

# 2026-12-30: 分组内模型 reasoning_effort 最大公约数白名单.
# 生产直探全部 5 组活跃成员 × 全部候选渠道: 除 "none" 外均返回 200
# (none 会被 MiniMax M4 / M3.1-Flash 判 400 2013); 白名单外值一律丢弃不转发.
REASONING_EFFORT_ALLOWED = frozenset({
    "minimal", "low", "medium", "high", "xhigh", "max",
})

# P2-B (2026-08-20): drop_params 不会剥离这些字段 (无论 channel 怎么配置)
# messages = 请求内容, model = 路由必需, stream = 传输模式
ALWAYS_KEEP_PARAMS = frozenset({"messages", "model", "stream"})

# V4.8.7: 已知 OpenAI 请求参数白名单 — 只对这些参数做自动 drop 学习
# 避免从错误消息里误提取非参数字符串
_KNOWN_REQUEST_PARAMS = frozenset({
    "reasoning_effort", "max_tokens", "temperature", "top_p",
    "frequency_penalty", "presence_penalty", "logprobs", "top_logprobs",
    "n", "stop", "seed", "response_format", "tools", "tool_choice",
    "user", "metadata", "stream_options", "service_tier",
    "prompt_cache_key", "store", "logit_bias",
})

import json
import os
import time
import logging
import asyncio
from datetime import datetime
from typing import Optional

import httpx
from fastapi.responses import StreamingResponse, JSONResponse, Response
from starlette.datastructures import Headers

from config import settings
from gateway.quota import concurrent_acquire, concurrent_release

logger = logging.getLogger(__name__)

# V6.5 S7 (production-review): fire-and-forget 任务登记 — 旧实现 create_task
# 后不保存引用, lifespan 关停时未等待即 engine.dispose(), 重启瞬间在途的
# usage/transcript/告警任务被取消 → 计量丢失。app.shutdown_drain_tasks()
# 关停前 gather 本集合 (task done 后自移除, 集合不膨胀)。
_pending_tasks: set = set()


def _spawn(coro):
    """登记式 fire-and-forget: 替代裸 loop.create_task, 关停可 drain。"""
    loop = asyncio.get_running_loop()
    task = loop.create_task(coro)
    _pending_tasks.add(task)
    task.add_done_callback(_pending_tasks.discard)
    return task


def _estimate_cost(
    channel: dict,
    model: str,
    input_tokens: int,
    output_tokens: int,
    cached_input_tokens=0,
    cache_read_input_tokens=0,
    cache_creation_input_tokens=0,
) -> Optional[float]:
    """V4.8.5: 按当期价格估算单次请求费用（元）。

    价格单位 = 元/百万tokens, token 数需除以 1_000_000.
    三类 cache token 互斥 (同一请求只有一种风格):
    - cached_input_tokens (OpenAI cache_hit) → cached_input_price
    - cache_read_input_tokens (Anthropic cache_read) → cached_input_price
    - cache_creation_input_tokens (Anthropic cache_write) → cache_write_price
    非 cache 的 input 部分按 input_price 计费.

    返回 None 表示价格未找到 (e.g. 999 兜底价 / model 不在价格表).
    """
    try:
        from gateway.router import route_engine
        now = datetime.now()
        price = route_engine._get_current_price(channel, model, now)
        if price is None:
            price = route_engine._get_fuzzy_price(channel, model, now)
        if price is None:
            return None
    except Exception as e:
        logger.debug(f"cost_estimate 价格查询失败: model={model} err={e}")
        return None

    input_price = price.get("input_price") or 0.0
    output_price = price.get("output_price") or 0.0
    cached_price = price.get("cached_input_price")  # 可能为 None
    cache_write = price.get("cache_write_price")     # 可能为 None

    # cache 命中的 input 部分按 cached_price 计费 (若有), 否则按 input_price
    cache_hit_tokens = (cached_input_tokens or 0) + (cache_read_input_tokens or 0)
    normal_input_tokens = max(input_tokens - cache_hit_tokens, 0)

    cost = 0.0
    cost += normal_input_tokens * input_price
    cost += (output_tokens or 0) * output_price
    if cache_hit_tokens > 0 and cached_price is not None:
        cost += cache_hit_tokens * cached_price
    elif cache_hit_tokens > 0:
        # 无 cached_price 定价, fallback 按 input_price (保守)
        cost += cache_hit_tokens * input_price
    if (cache_creation_input_tokens or 0) > 0 and cache_write is not None:
        cost += (cache_creation_input_tokens or 0) * cache_write

    return cost / 1_000_000  # 元/百万tokens → 元


def _estimate_list_cost(
    model: str,
    input_tokens: int,
    output_tokens: int,
) -> Optional[float]:
    """V6.0 Phase 2: 按官方标价估算单次请求费用（元）— 标价双轨的"标价"轨。

    数据源 = model_registry.list_input_price / list_output_price
    （人工维护的官方标价，跟渠道实际计费的 price_snapshots 无关）。
    用途：免费/订阅渠道（sensenova 0元 / glm coding plan）实付 cost_estimate=0 时，
    仍能回答"没有这些免费渠道，按官方价裸调要花多少"，量化节省金额。

    口径说明（有意从简）：
    - 不含缓存折扣/时段折扣 — 是"按官方标准价裸调"的上界估计
    - 返回 None = 标价未知（registry 无此模型 / list 价 NULL），
      聚合时该行不计入节省，由覆盖率指标暴露
    """
    try:
        from gateway.router import route_engine
        reg = route_engine._registry_cache.get(model)
        if reg is None:
            return None
        list_in = getattr(reg, "list_input_price", None)
        list_out = getattr(reg, "list_output_price", None)
        if list_in is None or list_out is None:
            return None
    except Exception as e:
        logger.debug(f"list_cost_estimate 标价查询失败: model={model} err={e}")
        return None

    return ((input_tokens or 0) * list_in + (output_tokens or 0) * list_out) / 1_000_000


def _strip_thinking_fields(body_dict: dict) -> dict:
    """V4.6.4+: 剥离 body 字典里的 thinking 相关字段 (返回新 dict, 不修改原对象)

    Args:
        body_dict: 已解析的 request body (dict)

    Returns:
        新 dict (剥离了 thinking/enable_thinking/reasoning_effort/reasoning/extended_thinking)

    Notes:
        - 只剥离顶层字段 (不递归 messages 内部, agent 可能把 reasoning 放 message 里)
        - immutable: 不修改输入 dict
    """
    if not any(k in body_dict for k in THINKING_FIELDS_TO_STRIP):
        return body_dict  # 没有 thinking 字段, 避免创建新 dict

    out = {k: v for k, v in body_dict.items() if k not in THINKING_FIELDS_TO_STRIP}
    return out


def _inject_thinking_off(body_dict: dict) -> dict:
    """思考控制 Phase B (2026-09-11): 注入 enable_thinking=false 压制模型原生思考

    与 _strip_thinking_fields 互补: 剥离只管客户端显式传参场景, 注入管
    agent 不传参时上游默认思考照跑的开销 (计量观察 W35/W36 思考比连续 >30%).

    规则:
    - 客户端已显式传 enable_thinking → 尊重客户端, 不注入 (返回原 dict)
    - 其余情况顶层注入 enable_thinking=False (OpenAI 风格)
    - 上游不认该参数报 400 时由既有 drop_params/auto_drop_params 机制兜底

    immutable: 不修改输入 dict.
    """
    if "enable_thinking" in body_dict:
        return body_dict  # 客户端显式传参, 不覆盖
    out = dict(body_dict)
    out["enable_thinking"] = False
    return out


def _extract_raw_reasoning_effort(body_dict: dict):
    """提取客户端思考强度原始值: 顶层 reasoning_effort 优先, 回落 reasoning.effort.

    ZCode / OpenAI Responses 客户端常传顶层 reasoning: {"effort": "high"},
    而非 reasoning_effort; 两种形态统一在此提取.
    """
    raw = body_dict.get("reasoning_effort")
    if raw is not None:
        return raw
    reasoning = body_dict.get("reasoning")
    if isinstance(reasoning, dict):
        return reasoning.get("effort")
    return None


def _normalize_reasoning_effort(raw) -> Optional[str]:
    """规范化 reasoning_effort 候选值; 非白名单/非字符串返回 None."""
    if not isinstance(raw, str):
        return None
    value = raw.strip().lower()
    return value if value in REASONING_EFFORT_ALLOWED else None


def _apply_reasoning_effort_policy(
    body_dict: dict, strip_other_thinking_fields: bool = True,
) -> tuple:
    """2026-12-30: 分组模型 reasoning_effort 选择性透传 + reasoning.effort 翻译

    返回 (out_dict, forwarded_value, dropped_raw):
    - forwarded_value: 实际写回 body 的规范化值 (None = 无有效值)
    - dropped_raw: 候选值存在但不在白名单 (e.g. "none") 时的原始值, 供日志

    规则:
    - 候选 = 顶层 reasoning_effort, 无则取 reasoning.effort;
    - 规范化 (strip + lower) 后仅 REASONING_EFFORT_ALLOWED 内放行;
    - strip_other_thinking_fields=True (渠道剥离模式): 先剥离全部 thinking 字段,
      再只写回合法的 reasoning_effort; False (渠道全透传模式): 只做翻译/规范化,
      不动其他字段.
    - immutable: 无变化时返回原 dict.
    """
    raw = _extract_raw_reasoning_effort(body_dict)
    normalized = _normalize_reasoning_effort(raw)
    dropped = None
    if raw is not None and normalized is None:
        dropped = raw if isinstance(raw, str) else repr(raw)

    if strip_other_thinking_fields:
        has_thinking = any(k in body_dict for k in THINKING_FIELDS_TO_STRIP)
        if not has_thinking and normalized is None:
            return body_dict, None, dropped
        out = {
            k: v for k, v in body_dict.items()
            if k not in THINKING_FIELDS_TO_STRIP
        }
        if normalized is not None:
            out["reasoning_effort"] = normalized
        return out, normalized, dropped

    if normalized is not None and body_dict.get("reasoning_effort") != normalized:
        out = dict(body_dict)
        out["reasoning_effort"] = normalized
        return out, normalized, dropped
    return body_dict, normalized, dropped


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


def _message_skeleton(body: bytes, limit: int = 2000, resolved_model: str = "") -> str:
    """V6.x (2026-10-23): 请求消息骨架 (transcript 取证 + V6.23k 用量信号源)

    request_body 按 transcript_log_max_body (50000) 截断, 图片重的请求在
    base64 处截断后消息结构不可见 (2026-10-23 取证 minimax 2013 实证)。
    骨架只记 role / tool_call_id / content 形态, ~百字节, 解析原始 body
    (截断前) 生成, 保住配对类 400 的取证能力。

    V6.23k (2026-12-05): 全状态写 + 首 token 汇总计数 — 前缀
    `s~u=<user轮数>,tc=<工具调用数>,tr=<工具结果数>[|m~<解析后模型>]`,
    截断 (limit) 只吃掉尾部消息细节, 汇总计数恒在。P3 用量信号 (多轮深度 /
    工具失败率) 直接数 token, 不用解析被截断的 body (生产 2026-12-05 实测
    96% 的 body 50000 截断导致 JSON 解析失败, 深度信号不可得)。
    """
    try:
        body_dict = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return ""
    parts = []
    tools = body_dict.get("tools")
    if tools is not None:
        parts.append(f"tools={len(tools) if isinstance(tools, list) else tools}")
    user_turns = 0
    tool_calls = 0
    tool_results = 0
    for m in body_dict.get("messages") or []:
        if not isinstance(m, dict):
            parts.append("?")
            continue
        role = m.get("role", "?")
        ct = m.get("content")
        if isinstance(ct, str):
            kind = "str"
        elif isinstance(ct, list):
            kinds = ",".join(
                str(p.get("type", "?")) for p in ct if isinstance(p, dict)
            )
            kind = f"list[{kinds}]"
        elif ct is None:
            kind = "none"
        else:
            kind = type(ct).__name__
        if role == "user":
            user_turns += 1
        if role == "assistant" and m.get("tool_calls"):
            calls = [tc for tc in m["tool_calls"] if isinstance(tc, dict)]
            tool_calls += len(calls)
            ids = ",".join(str(tc.get("id")) for tc in calls)
            parts.append(f"a~tc[{ids}]~{kind}")
        elif role == "tool":
            tool_results += 1
            parts.append(f"t~{m.get('tool_call_id')}~{kind}")
        else:
            parts.append(f"{str(role)[:4]}~{kind}")
    summary = f"s~u={user_turns},tc={tool_calls},tr={tool_results}"
    if resolved_model:
        summary += f"|m~{resolved_model}"
    return (summary + "|" + "|".join(parts))[:limit]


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


def _extract_unsupported_params(response, body: bytes) -> list[str]:
    """V4.8.7: 从上游 400 响应中提取被拒绝的参数名

    覆盖主流上游错误格式:
    1. OpenAI 风格: {"error": {"param": "reasoning_effort", ...}}
    2. 消息文本提取: "unsupported parameter: 'reasoning_effort'"
       / "unknown parameter 'reasoning_effort'"
       / "unrecognized request argument supplied: 'reasoning_effort'"

    安全过滤:
    - 只保留白名单 _KNOWN_REQUEST_PARAMS 中的参数名
    - 只保留 body 顶层已存在的 key (避免误杀)
    - ALWAYS_KEEP_PARAMS 永远不提取
    """
    try:
        data = response.json()
    except Exception:
        return []
    err = data.get("error", data) if isinstance(data, dict) else {}
    if not isinstance(err, dict):
        return []

    candidates: list[str] = []
    # 1. OpenAI 风格 error.param
    param = err.get("param")
    if isinstance(param, str) and param:
        candidates.append(param)

    # 2. 从 message 文本提取引号包裹的参数名
    msg = err.get("message", "")
    if isinstance(msg, str):
        import re
        for m in re.finditer(r"['\"]([a-z_][a-z0-9_]*)['\"]", msg):
            candidates.append(m.group(1))

    # 过滤: 白名单 + body 存在 + 非 ALWAYS_KEEP_PARAMS
    try:
        body_dict = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        body_dict = {}

    result: list[str] = []
    seen: set[str] = set()
    for p in candidates:
        p = p.strip().lower()
        if p in seen:
            continue
        if p in ALWAYS_KEEP_PARAMS:
            continue
        if p not in _KNOWN_REQUEST_PARAMS:
            continue
        if p not in body_dict:
            continue
        seen.add(p)
        result.append(p)
    return result


async def _auto_learn_drop_params(channel: dict, params: list[str]):
    """V4.8.7: 异步把新参数追加到 channel.drop_params, 刷新 router 缓存

    fire-and-forget: 不阻塞响应, 失败只 log.
    """
    try:
        from db.engine import async_session_factory
        from db.models import Channel
        from sqlalchemy import select
        from gateway.router import route_engine

        async with async_session_factory() as session:
            ch = (await session.execute(
                select(Channel).where(Channel.id == channel["id"])
            )).scalars().first()
            if not ch:
                return
            existing = _parse_drop_params(ch.drop_params)
            new_params = [p for p in params if p not in existing]
            if not new_params:
                return
            merged = existing + new_params
            ch.drop_params = json.dumps(merged, ensure_ascii=False)
            await session.commit()
            logger.warning(
                f"V4.8.7 auto-drop: channel={channel['name']} "
                f"learned {new_params} (drop_params={merged})"
            )
        try:
            await route_engine.invalidate_channel(channel["id"])
        except Exception:
            pass
    except Exception as e:
        # audit §E: 参数学习断链不可见会让 drop_params 永不生效, 升级 warning
        logger.warning("auto-learn drop_params 失败: channel=%s params=%s err=%r", channel.get("name"), params, e)


def _maybe_rewrite_body_model(
    body: bytes,
    channel: dict,
    requested_model: str = "",
    actual_model: Optional[str] = None,
) -> bytes:
    """V4.6.4 Issue 6: 改写 body.model 为 channel 实际模型名

    fallback 路径 router 选了 channel 但 model 名跟用户请求的不同。
    例: 用户请求 glm-5.2, channel 只有 zai-org/GLM-5.2。
    替换 body.model = channel 支持的 model, 上游能识别。

    V4.6.5: caller 传入 _channel_model (fuzzy 匹配的 price model),
    优先用它替换 body. 若 caller 未传 (None), fallback 到 _actual_model /
    requested_model.

    Args:
        body: 原始请求体字节
        channel: 渠道信息字典
        requested_model: 用户请求的 model 字符串
        actual_model: 显式传入的目标 model (优先于 channel["_actual_model"])

    Returns:
        改写后的 body 字节 (未改时原样返回)
    """
    actual_model = actual_model or channel.get("_channel_model") or channel.get("_actual_model") or requested_model
    if actual_model == requested_model:
        return body  # 无需改写

    try:
        body_json = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        logger.warning(f"body 解析失败, 跳过 model 替换: {e}")
        return body

    if body_json.get("model") == actual_model:
        return body  # 已是目标值, 不重复改

    old_model = body_json.get("model")
    body_json["model"] = actual_model
    logger.info(
        f"[V4.6.5 body model 替换] {old_model} -> {actual_model} "
        f"(channel={channel.get('name')})"
    )
    return json.dumps(body_json, ensure_ascii=False).encode("utf-8")


def _resolve_effective_base_url(channel):
    # P1-12: 解析 channel 实际使用的 base_url
    # 优先级: db.api_base ?? SENSENOVA_BASE_URL env (sensenova only) ?? db.base_url
    api_base = (channel.get("api_base") or "").strip()
    if api_base:
        return api_base.rstrip("/")
    db_base_url = (channel.get("base_url") or "").rstrip("/")
    if channel.get("provider") == "sensenova":
        env_override = os.getenv("SENSENOVA_BASE_URL", "").strip().rstrip("/")
        if env_override and env_override != db_base_url:
            return env_override
    return db_base_url


def _stable_prefix_cache_key(messages: list, seg_limit: int = 4096) -> str:
    """P3 (2026-08-21): 从 messages 提取稳定前缀的分段 hash cache key

    策略: sha256(全量 system 拼接 + "\\x1f" + 第一条非 system 消息)[:16]
    - 多轮 agent loop: system + 首条 user 跨轮不变 → 同 key → 上游同 cache shard → 前缀命中
    - 无 system 时 fallback 用首条 user 消息 (消灭全局空串 key)
    - 每段截断 seg_limit 字符, 避免超大 payload hash 开销
    """
    import hashlib

    def _msg_text(msg) -> str:
        """取 message 的文本内容 (str 或 content parts list)"""
        content = msg.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(
                p.get("text", "") for p in content
                if isinstance(p, dict) and p.get("type") == "text"
            )
        return ""

    system_parts = []
    first_non_system = None
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        if msg.get("role") == "system":
            system_parts.append(_msg_text(msg))
        elif first_non_system is None:
            first_non_system = _msg_text(msg)

    seg1 = "\n".join(system_parts)[:seg_limit]
    seg2 = (first_non_system or "")[:seg_limit]
    return hashlib.sha256(f"{seg1}\x1f{seg2}".encode("utf-8")).hexdigest()[:16]


def _inject_prompt_cache(body, channel):
    # P1-8: 给 request body 注入 prompt cache 标记
    # P3 (2026-08-21) 路径 A 优化: 分段 hash 稳定前缀 (system 全量 + 首条非 system),
    # 保留调用方已传的 prompt_cache_key, Anthropic 分支加 role 校验
    # 支持 2 种 cache 协议 (按 channel.api_style):
    # 1. Anthropic 风格: system 消息 + 第一条 user 消息加 cache_control
    # 2. OpenAI 风格: 加 prompt_cache_key parameter (稳定前缀分段 hash)
    # 触发条件 (caller 保证): channel.supports_prompt_cache=1
    try:
        body_json = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return body

    messages = body_json.get("messages")
    if not isinstance(messages, list) or not messages:
        return body

    api_style = (channel.get("api_style") or "openai").lower()

    if api_style == "anthropic":
        # Anthropic 风格: 给 system 消息 + 第一条 user 消息加 cache_control: ephemeral
        # (P3: 校验 role — 之前盲目标 messages[:2], assistant/tool 也可能被标)
        marked_user = False
        for msg in messages:
            if not isinstance(msg, dict) or msg.get("cache_control"):
                continue
            role = msg.get("role")
            if role == "system":
                msg["cache_control"] = {"type": "ephemeral"}
            elif role == "user" and not marked_user:
                msg["cache_control"] = {"type": "ephemeral"}
                marked_user = True
    else:
        # OpenAI 风格: prompt_cache_key parameter
        # P3: 调用方已传 key 时不覆盖 (跟 Anthropic 分支保留 cache_control 对称)
        if body_json.get("prompt_cache_key"):
            return body
        body_json["prompt_cache_key"] = _stable_prefix_cache_key(messages)

    return json.dumps(body_json, ensure_ascii=False).encode("utf-8")


def _build_aimc_headers(channel: dict, requested_model: str) -> dict:
    """Phase 3.E: 构造 X-AIMC-* 响应头

    五个 header (Phase 2.5 加 3 个, Phase 3.E 加 2 个):
    - X-AIMC-Actual-Model: 实际命中的 model (组路由时被替换, 精确路由时 = requested_model)
    - X-AIMC-Actual-Channel: 实际命中的 channel name (e.g. siliconflow_aggregator)
    - X-AIMC-Group-Id: 命中的 model group (仅组路由时有, e.g. tier:balanced)
    - X-AIMC-Actual-Tier: 实际命中 model 的能力档 (e.g. T2, 仅当 model 在 registry 时有)
    - X-AIMC-Actual-Capabilities: 实际命中 model 的 capabilities (JSON 字符串,
      e.g. '["reasoning","code"]', 仅当 model 在 registry 时有)

    用途: hermes-agent-cn 知道"我的 tier:balanced 实际打到哪个 model + channel",
    以及该 model 的能力档 / 能力标签, 方便 hermes-tray (通过 hermes-agent-cn)
    在 footer pill + stats page 展示。

    注意 (2026-07-29 Phase 2.10 E2E 发现):
    - _select_by_group 注入的 _actual_model / _group_id 是写在共享 channel dict 里
      (select_best_channel 返回的是 _channels_cache 里的对象, 不是 copy)
    - 后续精确路由命中**同一个 channel dict** 时, 这些字段仍残留, 污染响应头
    - 修法: 只在请求带 "tier:" / "scene:" 前缀时才信任 _actual_model
    - Phase 3.E 进一步: select_best_channel 返回前也写 _actual_model,
      所以精确路由时 _actual_model = requested_model 也成立 (不污染)
    """
    headers = {}
    # V4.6.5: 区分三个字段
    # - _registry_model: registry model_id (响应头用, e.g. glm-4.5v)
    # - _channel_model: fuzzy 匹配的 price model (body 替换用, e.g. zai-org/GLM-4.5V)
    # - _actual_model: V4.6.4 兼容, 精确路由时用 requested_model
    is_group_request = requested_model.startswith(("tier:", "scene:"))
    if is_group_request and channel.get("_registry_model"):
        actual_model = channel["_registry_model"]
    elif is_group_request and channel.get("_actual_model"):
        # 组路由 (V4.6.5 前): 用 _actual_model (Phase 2.4 注入)
        actual_model = channel["_actual_model"]
    else:
        # 精确路由: 用 requested_model (忽略 channel 里可能残留的 _actual_model 污染)
        actual_model = requested_model
    if actual_model:
        headers["X-AIMC-Actual-Model"] = actual_model
    if channel.get("name"):
        headers["X-AIMC-Actual-Channel"] = channel["name"]
    # group_id: 只在组路由请求 + channel 有 _group_id 时发
    if is_group_request and channel.get("_group_id"):
        headers["X-AIMC-Group-Id"] = channel["_group_id"]
    # Phase 3.E: tier / capabilities (从 channel._registry_* 读, 已在 router.py 注入)
    # tier: 简单字符串, 直接发
    if channel.get("_registry_tier"):
        headers["X-AIMC-Actual-Tier"] = channel["_registry_tier"]
    # capabilities: DB 存的是 JSON 字符串, 需要解析后重新序列化保证格式
    # (避免 "[\"reasoning\"]" 这种双重转义问题, 直接给 hermes-agent-cn 一个干净 JSON)
    caps_raw = channel.get("_registry_capabilities")
    if caps_raw:
        try:
            caps_list = json.loads(caps_raw)
            # 列表才有意义, 字典/字符串 fallback 成空
            if isinstance(caps_list, list):
                headers["X-AIMC-Actual-Capabilities"] = json.dumps(caps_list, ensure_ascii=False)
            else:
                headers["X-AIMC-Actual-Capabilities"] = "[]"
        except (ValueError, TypeError):
            headers["X-AIMC-Actual-Capabilities"] = "[]"
    return headers


async def forward_request(
    channel: dict, body: bytes, headers: Headers,
    requested_model: str = "", actual_model: Optional[str] = None,
    caller_id: Optional[int] = None,
    caller_key_id: Optional[int] = None,
    failed_channels: Optional[list] = None,
    model_in_group: bool = False,
):
    """将请求透传到上游渠道

    Args:
        channel: 渠道信息字典，包含 base_url, api_key 等
        body: 原始请求体字节
        headers: 原始请求头
        requested_model: 请求的 model 字符串 (用户原始请求, 用于响应头 X-AIMC-Actual-Model)
        actual_model: V4.6.4+ — router fallback 路径选择的 channel 模型名
                      (可能跟 requested_model 不同, 此时会替换 body.model)
        caller_id: V4.8 — 调用者 user_id (从 request.state 透传), 写入 usage_logs.caller_id
        caller_key_id: V4.8.1 — api_keys.id (从 request.state 透传), 写入 usage_logs.key_id
        failed_channels: V6.18 — 本跳之前已失败的渠道列表 (routes.py 累积),
                      落 usage_logs.failed_channels 供看板下钻失败链
        model_in_group: 2026-12-30 — actual_model 是否属于某分组活跃成员;
                      为 True 且全局开关开启时, 选择性透传白名单内 reasoning_effort

    Returns:
        StreamingResponse 或 JSONResponse
    """
    # V4.6.4: fallback 路径 router 选了 channel 但 model 名跟用户请求的不同
    # 例: 用户请求 deepseek-v2.5, channel 只有 deepseek-ai/DeepSeek-V3
    # 替换 body.model = channel 支持的 model, 上游能识别
    actual_model = actual_model or requested_model

    # 2026-12-30: 分组模型 reasoning_effort 最大公约数放行 (需全局开关开 + 模型在组)
    _effort_passthrough = bool(
        model_in_group and getattr(settings, "reasoning_effort_passthrough", True)
    )
    _forwarded_effort: Optional[str] = None

    # V4.6.4: thinking 剥离 (默认启用, channel.disable_thinking_pass_through=1)
    # 某些上游 (minimax deepthink) 即使不传 enable_thinking 也强制输出 thinking.
    # 剥离 request 里的 thinking/enable_thinking/reasoning_effort/extended_thinking 字段
    # → 节省 token + agent loop 更快
    # 2026-12-30: 分组模型在剥离模式下选择性保留白名单内 reasoning_effort.
    _strip_mode = bool(channel.get("disable_thinking_pass_through", 1))
    if _strip_mode or _effort_passthrough:
        try:
            import json as _tjson
            _body_dict = _tjson.loads(body)
            if _effort_passthrough:
                _new_body, _forwarded_effort, _dropped_effort = _apply_reasoning_effort_policy(
                    _body_dict, strip_other_thinking_fields=_strip_mode,
                )
                if _new_body is not _body_dict:
                    body = _tjson.dumps(_new_body, ensure_ascii=False).encode("utf-8")
                    if _strip_mode:
                        _stripped = [
                            k for k in THINKING_FIELDS_TO_STRIP
                            if k in _body_dict
                            and not (k == "reasoning_effort" and _forwarded_effort)
                        ]
                        if _stripped:
                            logger.info(
                                f"[V4.6.4 thinking 剥离] channel={channel.get('name')} "
                                f"stripped={_stripped}"
                            )
                    if _forwarded_effort:
                        logger.info(
                            f"[reasoning_effort 透传] channel={channel.get('name')} "
                            f"model={actual_model} value={_forwarded_effort}"
                        )
                    if _dropped_effort is not None:
                        logger.info(
                            f"[reasoning_effort 丢弃] channel={channel.get('name')} "
                            f"model={actual_model} value={str(_dropped_effort)[:64]}"
                        )
            else:
                _stripped_body = _strip_thinking_fields(_body_dict)
                if _stripped_body is not _body_dict:  # 有字段被剥离
                    _stripped = [k for k in THINKING_FIELDS_TO_STRIP if k in _body_dict]
                    body = _tjson.dumps(_stripped_body, ensure_ascii=False).encode("utf-8")
                    logger.info(f"[V4.6.4 thinking 剥离] channel={channel.get('name')} stripped={_stripped}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            pass  # 非 JSON body, 跳过

    # 思考控制 Phase B (2026-09-11): 渠道开 disable_thinking_inject=1 时
    # 注入 enable_thinking=false 压制模型原生思考 (agent 不传参场景).
    # 客户端显式传参不覆盖; 上游不认参数靠 drop_params 兜底.
    # 2026-12-30: 已透传 reasoning_effort 时跳过注入, 避免两参数互相打架.
    if channel.get("disable_thinking_inject", 0):
        try:
            import json as _tjson
            _body_dict = _tjson.loads(body)
            # V6.5 (2026-09-16): 会话已带 CoT (assistant 有 reasoning_content) 时
            # 不再注入 enable_thinking=false — 强关思考会抹掉该渠道轮次的 CoT,
            # 产生混合历史, 后续落到 DeepSeek 官方 (requires_reasoning_echo) 会被 400.
            _has_cot = any(
                isinstance(m.get("reasoning_content"), str)
                for m in (_body_dict.get("messages") or [])
                if m.get("role") == "assistant"
            )
            _has_effort = bool(_forwarded_effort) or ("reasoning_effort" in _body_dict)
            if not _has_cot and not _has_effort:
                _injected_body = _inject_thinking_off(_body_dict)
                if _injected_body is not _body_dict:  # 实际注入了
                    body = _tjson.dumps(_injected_body, ensure_ascii=False).encode("utf-8")
                    logger.info(
                        f"[Phase B thinking 注入] channel={channel.get('name')} "
                        f"enable_thinking=false"
                    )
        except (json.JSONDecodeError, UnicodeDecodeError):
            pass  # 非 JSON body, 跳过

    # P2-B (2026-08-20): 按 channel.drop_params 剥离不支持的上游参数
    # 在 thinking strip 之后, model rewrite 之前, 只过滤 body 顶层 key
    new_body, dropped = _drop_params(body, channel)
    if dropped:
        body = new_body
        logger.info(f"[P2-B drop_params] channel={channel.get('name')} dropped={dropped}")

    # V4.6.5: body 替换用 _channel_model (router fuzzy 匹配的 price model, 上游认识)
    # _channel_model 由 router._select_by_group / router.select_best_channel 写入
    # (e.g. zai-org/GLM-4.5V for glm-4.5v). 跟 _actual_model (响应头用 registry model) 分离.
    channel_model = channel.get("_channel_model")
    if channel_model and channel_model != requested_model:
        body = _maybe_rewrite_body_model(body, channel, requested_model, channel_model)
    elif actual_model != requested_model:
        body = _maybe_rewrite_body_model(body, channel, requested_model, actual_model)

    # V6.5 (2026-09-16): requires_reasoning_echo 渠道 (DeepSeek 官方) 转发前补齐
    # 缺失的 reasoning_content 占位, 避免带 tools 的混合历史被上游 400.
    if channel.get("requires_reasoning_echo"):
        body = _fill_reasoning_content(body)

    # V6.x (2026-10-23): sanitize_tool_history 渠道 (MiniMax) 转发前清洗
    # tool_call/tool_result 配对 — 孤儿/错位/缺失三种形态全部 2013 400
    # (上游直探复现 + 清洗后形态实测 200), 同 reasoning echo 渠道标记模式.
    if channel.get("sanitize_tool_history"):
        body = _sanitize_tool_history(body)

    # V6.x (2026-12-31): sanitize_message_reasoning 渠道 (sensenova) 转发前删除
    # assistant 消息里与 reasoning_content 并存的 reasoning 字段 — 双字段 400
    # (上游直探复现: 单独任一字段 200, 双字段 400), 同 tool 历史清洗渠道标记模式.
    if channel.get("sanitize_message_reasoning"):
        body = _sanitize_message_reasoning(body)

    # 构建上游请求头
    forward_headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {channel['api_key']}",
    }
    # 本地模型 (Ollama / vllm / LM Studio / llama.cpp):
    # - Ollama 完全忽略 Authorization, 多发一个 header 也不影响
    # - vllm 严格: 多余的 "Bearer no-key-required" 可能被当作无效 token 拒绝
    # - LM Studio: 同 Ollama, 容忍
    # 稳妥做法: provider_type=local 时跳过 Authorization header
    if channel.get("provider_type") == "local":
        forward_headers.pop("Authorization", None)

    # 判断是否为流式请求
    try:
        body_json = json.loads(body)
        is_stream = body_json.get("stream", False)
    except (json.JSONDecodeError, UnicodeDecodeError):
        is_stream = False

    # Phase 2.5: 构造 X-AIMC-* 响应头 (在 group 路由时注入 _actual_model 等)
    # V4.6.4: 传 actual_model 让 _build_aimc_headers 用 fallback 后的真实 model 名
    aimc_headers = _build_aimc_headers(channel, actual_model)

    # P1-8 (2026-08-14): prompt cache headers 注入
    # 只在 channel.supports_prompt_cache=1 时启用
    # Anthropic 风格: messages[0] (system) 加 cache_control: {type: "ephemeral"}
    # OpenAI 风格: 加 prompt_cache_key parameter (用 system content hash)
    # V4.9.3: settings.prompt_cache_inject_enabled 全局开关 (A/B 对比用)
    if channel.get("supports_prompt_cache") and settings.prompt_cache_inject_enabled:
        try:
            body = _inject_prompt_cache(body, channel)
        except Exception as e:
            logger.warning(f"[P1-8] prompt cache 注入失败 (非致命): {e}")

    base_url = _resolve_effective_base_url(channel)
    target_url = f"{base_url.rstrip('/')}/chat/completions"

    start_time = time.time()

    try:
        if is_stream:
            return await _forward_stream(
                target_url, forward_headers, body, channel, start_time, aimc_headers,
                requested_model, caller_id, caller_key_id, failed_channels,
            )
        else:
            return await _forward_normal(
                target_url, forward_headers, body, channel, start_time, aimc_headers,
                requested_model, caller_id, caller_key_id, failed_channels,
            )
    except httpx.TimeoutException:
        logger.error(f"上游超时: {channel['name']} ({target_url})")
        # V6.x 超时连击软降级 (2026-11-04): 内存计数 → 阈值触发同价层换手
        # (超时无 DB 痕, 内存计数是唯一信号源; 计数失败不影响 504 返回)
        try:
            from gateway.router import route_engine
            route_engine.record_upstream_timeout(channel.get("name"))
        except Exception as _e:
            logger.warning(f"超时计数失败 (非致命): {_e}")
        # V6.x 超时失败落库 (2026-11-04): 超时在 client.send() 前就抛出,
        # 走不到 stream/normal 失败分支的落库逻辑, 看板完全隐身 (11-03 晚
        # taotoken 28 笔超时零记录实证)。补一行 tokens=0 的 usage_logs,
        # error_type 用分类器 (504 → upstream_5xx)。
        try:
            from gateway.error_classifier import classify
            info = classify(504, "Upstream timeout", None)
            loop = asyncio.get_running_loop()
            task = _spawn(_write_usage_log(
                channel_id=channel.get("id"),
                account_id=channel.get("account_id"),
                # 2026-12-09: 走 _resolve_actual_model (优先 _registry_model),
                # 避免组路由超时把 usage_logs.model 误记为 "tier:flagship"/"tier:strong"
                model=_resolve_actual_model(
                    channel, requested_model, fallback_model=actual_model
                ),
                input_tokens=0,
                output_tokens=0,
                status_code=504,
                latency_ms=int((time.time() - start_time) * 1000),
                group_id=_extract_group_id(requested_model),
                caller_id=caller_id,
                caller_key_id=caller_key_id,
                error_msg="Upstream timeout",
                error_type=info.category.value,
                error_code=info.error_code,
                needs_human=info.needs_human,
                failed_channels=failed_channels,
            ))
            task.add_done_callback(_log_task_result)
        except RuntimeError as _e:
            logger.warning(f"超时失败落库 create_task 失败: {_e}, 跳过")
        return JSONResponse(
            status_code=504,
            content={"error": {"message": "Upstream timeout", "type": "gateway_timeout"}},
            headers=aimc_headers,
        )
    except httpx.ConnectError as e:
        logger.error(f"上游连接失败: {channel['name']} - {e}")
        return JSONResponse(
            status_code=502,
            content={"error": {"message": "Upstream connection failed", "type": "gateway_error"}},
            headers=aimc_headers,
        )
    except Exception as e:
        logger.error(f"转发异常: {channel['name']} - {e}")
        return JSONResponse(
            status_code=500,
            content={"error": {"message": "Internal gateway error", "type": "internal_error"}},
            headers=aimc_headers,
        )


async def _forward_stream(
    url: str, headers: dict, body: bytes, channel: dict, start_time: float,
    aimc_headers: dict | None = None,
    requested_model: str = "",
    caller_id: Optional[int] = None,
    caller_key_id: Optional[int] = None,
    failed_channels: Optional[list] = None,
) -> StreamingResponse:
    """流式透传：原样传递字节给客户端

    P0-1 (2026-08-19): 透传的同时用滑动缓冲累积字节, 在流结束时
    扫描末尾 SSE chunk 提取 usage, 调用 _schedule_stream_usage_log 记录。
    不解析/改变发给客户端的字节, usage 提取只在 finally 里离线扫描缓冲。

    V4.8: caller_id 透传到 _schedule_stream_usage_log -> _write_usage_log
    V4.8.1: caller_key_id 透传到 _schedule_stream_usage_log -> _write_usage_log
    """

    client = httpx.AsyncClient(timeout=httpx.Timeout(settings.request_timeout, connect=10.0))

    req = client.build_request(
        method="POST",
        url=url,
        headers=headers,
        content=body,
    )

    # V6.6: concurrent 维度真实计数 — 转发前 +1, 流结束/异常时 -1 (幂等)。
    # in-flight 覆盖整个上游流 (含流式 body), 进程重启归零属预期。
    account_id = channel.get("account_id")
    concurrent_acquire(account_id)
    _concurrent_released = False

    def _release_concurrent_once() -> None:
        nonlocal _concurrent_released
        if not _concurrent_released:
            _concurrent_released = True
            concurrent_release(account_id)

    try:
        response = await client.send(req, stream=True)
    except Exception:
        _release_concurrent_once()
        await client.aclose()
        raise

    try:
        # V4.9.1 修复: stream 模式下 response.text 会失败 (body 还在 stream),
        # 必须先 await response.aread() 缓冲到内存, 才能用 .text 提取 error code/message.
        # 不然 classify(429, None, None) 走 status_code fallback 误判为 rate_limited,
        # 错过 quota_exhausted 关键字, needs_human 永远不触发.
        if response.status_code >= 400:
            try:
                await response.aread()
            except Exception:
                pass

        # V4.9: 上游响应 → error_classifier 统一处理 cooldown + needs_human
        _update_cooldown(channel, response)

        # Phase 2E: 上游错误 (5xx + 401/403) 触发告警
        # 529: MiniMax 非标"服务过载"码 (V6.17d) — 同 5xx 计入告警
        if response.status_code in (401, 403, 500, 502, 503, 504, 529):
            _schedule_alert(channel, response)

        # V4.8.7: 流式 400 同样自动学习 drop_params
        if response.status_code == 400 and channel.get("auto_drop_params", 1):
            bad_params = _extract_unsupported_params(response, body)
            if bad_params:
                try:
                    loop = asyncio.get_running_loop()
                    _spawn(_auto_learn_drop_params(channel, bad_params))
                except RuntimeError:
                    pass

        # V6.7 (2026-09-17): 流式错误体缓冲返回 — 上游 status>=400 时客户端
        # 尚未收到任何字节 (错误体已 aread() 缓冲), 用普通 Response 返回,
        # 让 routes 的 failover 循环 / failed_channels 注入对流式与非流式一视同仁。
        # 旧行为: 包成 StreamingResponse(429) 原样透传 → 流式请求零 failover
        # (生产 2026-09-17 双 429 实证: sensenova/modelscope 限流直接打穿到
        #  ZCode, provider_code=insufficient_quota 还让客户端判 retryable=false)。
        if response.status_code >= 400:
            error_body = b""
            try:
                error_body = response.content or b""
            except Exception:
                pass
            _release_concurrent_once()
            await response.aclose()
            await client.aclose()
            latency_ms = int((time.time() - start_time) * 1000)
            logger.info(
                f"[Stream] {channel['name']} -> {response.status_code} ({latency_ms}ms)"
            )
            _schedule_stream_usage_log(
                channel, response.status_code, latency_ms,
                requested_model, error_body, caller_id, caller_key_id,
                failed_channels=failed_channels,
            )
            if settings.transcript_log_enabled:
                try:
                    _schedule_transcript_log(
                        channel, body, None, requested_model,
                        caller_id, caller_key_id,
                        stream_status=response.status_code,
                        stream_body=error_body,
                    )
                except Exception as e:
                    logger.debug(f"[V4.9.3] stream 转录记录失败 (非致命): {e}")
            return Response(
                content=error_body,
                status_code=response.status_code,
                media_type=response.headers.get("content-type", "application/json"),
            )
    except Exception:
        # 发送后的预处理若抛异常, generator 不会运行 — 在此释放并发计数
        _release_concurrent_once()
        try:
            await response.aclose()
        except Exception:
            pass
        await client.aclose()
        raise

    async def stream_generator():
        # P0-1: 滑动缓冲, 只保留末尾 N 字节用于扫描 usage chunk
        # usage 出现在流的最后 (OpenAI: [DONE] 前一个 chunk; Anthropic: message_delta 事件)
        # 保留 64KB 足以覆盖绝大多数 usage chunk, 避免大流量时内存膨胀
        tail_buffer = bytearray()
        TAIL_LIMIT = 65536
        # V4.9.3: 转录用全量缓冲 (不做滑动窗口, 但受 transcript_log_max_body 截断)
        full_buffer = bytearray() if settings.transcript_log_enabled else None
        # V6.10 (2026-09-20): 流式首 token 到达延迟 (TTFT) — 首个数据 chunk
        # 到达时刻相对请求开始 (proxy.py forward_request 的 start_time)。
        # 非流式/错误流保持 None; 只记一次。
        first_token_ms: Optional[int] = None
        stream_timed_out = False
        try:
            # V6.7: status>=400 的错误已在上方缓冲返回, 走到这里的流一律 2xx/3xx,
            # aread()/StreamConsumed 防护随 prebuffered 机制一并移除。
            async for chunk in response.aiter_raw():
                if first_token_ms is None and chunk:
                    first_token_ms = int((time.time() - start_time) * 1000)
                # 透传给客户端 (原样, 不修改)
                yield chunk
                # 累积到尾部缓冲用于事后提取 usage
                tail_buffer.extend(chunk)
                if len(tail_buffer) > TAIL_LIMIT:
                    # 只保留末尾 TAIL_LIMIT 字节 (滑动窗口)
                    del tail_buffer[: len(tail_buffer) - TAIL_LIMIT]
                # V4.9.3: 转录全量累积 (截断上限内)
                if full_buffer is not None:
                    full_buffer.extend(chunk)
        except httpx.TimeoutException:
            # 2026-12-09: 流式响应已发头后中途读超时无法 failover, 捕获避免
            # ASGI 抛出整屏未捕获堆栈, 并计入上游超时突发软降级信号源
            stream_timed_out = True
            logger.warning(
                f"[Stream] 上游流式读超时 (已发响应头, 无法 failover): "
                f"{channel['name']} ({url})"
            )
            try:
                from gateway.router import route_engine
                route_engine.record_upstream_timeout(channel.get("name"))
            except Exception as _e:
                logger.warning(f"流式超时计数失败 (非致命): {_e}")
        finally:
            _release_concurrent_once()
            await response.aclose()
            await client.aclose()
            latency_ms = int((time.time() - start_time) * 1000)
            effective_status = 504 if stream_timed_out else response.status_code
            logger.info(
                f"[Stream] {channel['name']} -> {effective_status} ({latency_ms}ms)"
            )
            # P0-1: 从尾部缓冲提取 usage 并记录 (不阻塞, fire-and-forget)
            try:
                _schedule_stream_usage_log(
                    channel,
                    effective_status,
                    latency_ms,
                    requested_model,
                    b"Upstream stream read timeout" if stream_timed_out else bytes(tail_buffer),
                    caller_id,
                    caller_key_id,
                    first_token_ms=first_token_ms,
                    failed_channels=failed_channels,
                )
            except Exception as e:
                logger.debug(f"[P0-1] stream usage 记录失败 (非致命): {e}")
            # V4.9.3: 请求/响应转录 (诊断用, 默认关)
            if full_buffer is not None:
                try:
                    _schedule_transcript_log(
                        channel, body, None, requested_model,
                        caller_id, caller_key_id,
                        stream_status=response.status_code,
                        stream_body=bytes(full_buffer),
                    )
                except Exception as e:
                    logger.debug(f"[V4.9.3] stream 转录记录失败 (非致命): {e}")

    # 透传上游响应头（过滤掉 hop-by-hop 头）
    response_headers = {}
    for key, value in response.headers.items():
        if key.lower() not in ("transfer-encoding", "connection", "content-length"):
            response_headers[key] = value
    # Phase 2.5: 注入 X-AIMC-* 头 (覆盖同名 from upstream, 保证 client 看到的是 AIMC 实际命中)
    if aimc_headers:
        response_headers.update(aimc_headers)

    return StreamingResponse(
        stream_generator(),
        status_code=response.status_code,
        headers=response_headers,
        media_type=response.headers.get("content-type", "text/event-stream"),
    )


async def _forward_normal(
    url: str, headers: dict, body: bytes, channel: dict, start_time: float,
    aimc_headers: dict | None = None,
    requested_model: str = "",
    caller_id: Optional[int] = None,
    caller_key_id: Optional[int] = None,
    failed_channels: Optional[list] = None,
) -> JSONResponse:
    """非流式转发：等待完整响应后返回

    V4.6.1: 接收 requested_model 透传给 _schedule_usage_log
    V4.8: 接收 caller_id 透传给 _schedule_usage_log
    V4.8.1: 接收 caller_key_id 透传给 _schedule_usage_log
    """

    # V6.6: concurrent 维度真实计数 — 覆盖上游调用窗口 (非流式到响应返回即止)
    account_id = channel.get("account_id")
    concurrent_acquire(account_id)
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(settings.request_timeout, connect=10.0)) as client:
            response = await client.post(url, headers=headers, content=body)
    finally:
        concurrent_release(account_id)

    latency_ms = int((time.time() - start_time) * 1000)
    logger.info(f"[Normal] {channel['name']} -> {response.status_code} ({latency_ms}ms)")

    # V4.9: 上游响应 → error_classifier 统一处理 cooldown + needs_human
    _update_cooldown(channel, response)

    # Phase 2E: 上游错误 (5xx + 401/403) 触发告警
    # 529: MiniMax 非标"服务过载"码 (V6.17d) — 同 5xx 计入告警
    if response.status_code in (401, 403, 500, 502, 503, 504, 529):
        _schedule_alert(channel, response)

    # V4.8.7: 上游 400 时自动学习 drop_params
    if response.status_code == 400 and channel.get("auto_drop_params", 1):
        bad_params = _extract_unsupported_params(response, body)
        if bad_params:
            try:
                loop = asyncio.get_running_loop()
                _spawn(_auto_learn_drop_params(channel, bad_params))
            except RuntimeError:
                pass

    # 尝试记录用量（异步，不阻塞响应）
    _schedule_usage_log(channel, response, latency_ms, requested_model, caller_id, caller_key_id,
                        failed_channels=failed_channels)

    # V4.9.3: 请求/响应转录 (诊断用, 默认关)
    if settings.transcript_log_enabled:
        _schedule_transcript_log(
            channel, body, response, requested_model,
            caller_id, caller_key_id,
        )

    return JSONResponse(
        status_code=response.status_code,
        content=response.json() if response.headers.get("content-type", "").startswith("application/json") else {"raw": response.text},
        headers=aimc_headers or {},
    )


def _extract_group_id(requested_model: str) -> str | None:
    """Phase 3.A: 从 requested_model 提取 group_id

    - tier:xxx / scene:xxx 前缀 → 返回 group_id (e.g. "tier:balanced")
    - 精确模型名 → 返回 None (不需要记录 group)
    - V4.6.5 fix: 剥离 /model 后缀, 跟 router.py select_channel 对齐
      (e.g. "tier:vision/glm-4.5v" → "tier:vision", 否则 dashboard 显示两行)
    """
    if requested_model and requested_model.startswith(("tier:", "scene:")):
        return requested_model.split("/")[0]
    return None


def _update_cooldown(channel: dict, status_code_or_response) -> None:
    """V4.6.1 → V4.9: 路由转发后更新 cooldown_manager.

    V4.9 重构:
    - 接收 httpx.Response 对象 (或仅 status_code 兼容旧调用)
    - 用 error_classifier.classify 决定 cooldown 行为
    - 200 → mark_success
    - needs_human=True (quota/auth) → mark_failure + needs_human=True
    - network_transient/5xx/rate_limited → mark_failure (按 suggested_cooldown_seconds)
    - client_error → 不动 (不进 cooldown)

    channel 无 account_id 时静默跳过.
    """
    account_id = channel.get("account_id")
    if not account_id:
        return
    # V6.10: 模型桶级隔离的上游模型名 — 与 router 候选过滤的
    # ch.get("_channel_model") or model 保持同键 (taotoken 两桶即各自 canonical 名)
    cooldown_model = (
        channel.get("_channel_model")
        or channel.get("_registry_model")
        or channel.get("_actual_model")
        or ""
    )
    try:
        import httpx as _httpx
        from gateway.cooldown import cooldown_manager
        from gateway.error_classifier import ErrorCategory, classify

        # 向后兼容: 只传 status_code (int) 时走老逻辑
        if isinstance(status_code_or_response, int):
            status_code = status_code_or_response
            response_body = None
        else:
            # httpx.Response
            status_code = status_code_or_response.status_code
            try:
                response_body = status_code_or_response.text
            except Exception:
                response_body = None

        if status_code == 200:
            cooldown_manager.mark_success(account_id, model=cooldown_model or None)
            return

        info = classify(status_code, response_body, None)

        # client_error 不进 cooldown (跟旧规则一致)
        # V6.x: context_window 同为客户端侧错误, 行为中性不冷却
        if info.category in (ErrorCategory.CLIENT_ERROR, ErrorCategory.CONTEXT_WINDOW):
            return

        # 走 mark_failure(error_info=...) 新签名 (由 Commit 2 实现)
        # V6.4.x: 传同渠道兄弟账号 — 共享池限流 (sensenova 双账号同池) 时
        # cooldown_manager 做渠道级同步, 消除账号轮换乒乓
        try:
            from gateway.router import route_engine as _route_engine
            _siblings = _route_engine.sibling_account_ids(
                channel.get("id"), account_id
            )
        except Exception:
            _siblings = []
        cooldown_manager.mark_failure(
            account_id, error_info=info, sibling_account_ids=_siblings,
            model=cooldown_model or None,
        )

        # V4.9: needs_human=True 的错误触发专门告警 (quota/auth/model_unsupported)
        # 之前的 _schedule_alert 只覆盖 5xx+401/403, 漏了 420/余额不足等
        # V6.4 fix (2026-09-11): _update_cooldown 是同步函数, 直接调用协程只会
        # 创建未 await 的 coroutine (生产日志 RuntimeWarning 实证, 9/10).
        # _update_cooldown 总在 async 请求处理路径内被调, running loop 必在;
        # 兜底 log 防御性保留.
        if info.needs_human:
            try:
                loop = asyncio.get_running_loop()
                _spawn(_schedule_alert_with_info(channel, info))
            except RuntimeError:
                logger.warning(
                    f"[needs_human 无 running loop, 告警丢失] "
                    f"channel={channel.get('name')} {info.category.value}"
                )
    except Exception as e:
        # audit §E: 冷却安全网链 (classify/mark_failure) 断裂会让 429 自愈失效,
        # 原 debug 级不可见。非预期异常升级 warning; 常见的 httpx 解析小问题仍低噪。
        logger.warning(
            "_update_cooldown 异常 (冷却未更新): channel=%s account=%s err=%r",
            channel.get("name"), account_id, e,
        )


def _resolve_actual_model(channel: dict, requested_model: str, fallback_model: str = "") -> str:
    """统一解析实际命中的 model 名 (P0-3 fix + V4.6.5)

    背景: router 注入的 _actual_model / _registry_model 写在共享 channel dict 上
    (非 copy), 组路由命中后该字段会残留, 后续精确路由命中同一 channel 时
    _actual_model 仍是上一次组路由的值, 导致 usage_logs.model 记错.

    规则 (与 _build_aimc_headers 保持一致):
    - 组路由 (requested_model 以 tier:/scene: 开头) 且 channel 有 _registry_model
      -> 用 _registry_model (V4.6.5: registry model_id, e.g. glm-4.5v)
    - 组路由 且 channel 有 _actual_model (V4.6.5 前兼容)
      -> 用 _actual_model
    - 其他 -> 用 requested_model, 再 fallback 到 fallback_model (上游返回的 model)

    注意: 用 _registry_model 而非 _channel_model — usage_logs 记的是
    registry 侧 model_id (e.g. "glm-4.5v"), 不是上游 price model 名
    (e.g. "zai-org/GLM-4.5V"), 跟 model_registry 表对齐, 方便统计.
    """
    is_group_request = bool(requested_model) and requested_model.startswith(("tier:", "scene:"))
    if is_group_request:
        # V4.6.5: 优先 _registry_model, fallback _actual_model (V4.6.5 前路径)
        if channel.get("_registry_model"):
            return channel["_registry_model"]
        if channel.get("_actual_model"):
            return channel["_actual_model"]
    # P2-A: 精确路由 fallback 链 — _channel_model (fuzzy match 后的上游名)
    # 优先于 requested_model, 避免上游 400 错误响应无 model 字段时 usage_logs.model 为空
    return channel.get("_channel_model") or requested_model or fallback_model or ""


def _parse_reasoning_tokens(usage: dict):
    """V6.x: 从 usage dict 解析思考 token (OpenAI 风格)

    来源: usage.completion_tokens_details.reasoning_tokens
    (kimi/glm/deepseek 等思考型模型按此风格返回; Anthropic 风格无此字段)
    Returns: int 或 None (上游未返回)
    """
    if not isinstance(usage, dict):
        return None
    completion_details = usage.get("completion_tokens_details")
    if isinstance(completion_details, dict):
        v = completion_details.get("reasoning_tokens")
        if isinstance(v, int):
            return v
    return None


def _parse_cache_tokens(usage: dict):
    """从 usage dict 解析 cache token (OpenAI + Anthropic 风格)

    Returns: (cached_input_tokens, cache_read_input_tokens, cache_creation_input_tokens)
    每个 None = 上游未返回该字段
    """
    cached_input_tokens = None
    cache_read_input_tokens = None
    cache_creation_input_tokens = None

    # OpenAI: usage.prompt_tokens_details.cached_tokens
    prompt_details = usage.get("prompt_tokens_details")
    if isinstance(prompt_details, dict):
        v = prompt_details.get("cached_tokens")
        if isinstance(v, int):
            cached_input_tokens = v

    # Anthropic: usage.cache_read_input_tokens + cache_creation_input_tokens
    v = usage.get("cache_read_input_tokens")
    if isinstance(v, int):
        cache_read_input_tokens = v
    v = usage.get("cache_creation_input_tokens")
    if isinstance(v, int):
        cache_creation_input_tokens = v

    return cached_input_tokens, cache_read_input_tokens, cache_creation_input_tokens


def _schedule_usage_log(channel: dict, response: httpx.Response, latency_ms: int, requested_model: str = "", caller_id: Optional[int] = None, caller_key_id: Optional[int] = None,
                         failed_channels: Optional[list] = None):
    """异步记录用量日志（fire-and-forget）

    Phase 3.A: 接收 requested_model, 提取 group_id 写入 usage_logs
    - 精确模型路由: group_id = NULL
    - 组路由: group_id = "tier:xxx" / "scene:xxx"

    P0-3 fix (2026-08-19): model 名解析改用 _resolve_actual_model
    - 加 is_group_request 守卫, 避免共享 channel dict 的 _actual_model 残留污染
    - fallback 到 requested_model, 再 fallback 到上游响应 data.model

    V4.8: caller_id 透传到 _write_usage_log (多用户计量)
    V4.8.1: caller_key_id 透传到 _write_usage_log (多 key label 下钻)

    V6.18 (2026-10-22): 非流式失败补分类落库
    - 旧行为: 4xx/5xx 响应体无 usage 字段 → 落库行 error_type/error_code/
      error_msg 全空 (生产近 3 天 224 条 400 + 283 条 429 + 19 条 5xx 空),
      看板上只看得到状态码, 看不到归类; 响应体非 JSON 时连行都不落。
    - 新行为: 失败时补 classify() 分类 (error_type/error_code/error_msg/
      needs_human) + 失败链 (failed_channels); 响应体非 JSON 也照落。
      **成本口径不变** — 仍走下面的 usage/cost 计算 (失败请求 usage 为空 →
      cost_estimate=0.0, 与生产存量 224 条 400 行一致), 不改统计口径。
    """
    try:
        _is_failure = response.status_code >= 400
        if _is_failure:
            # 失败响应体可能非 JSON (HTML 错误页) — 不能让 .json() 抛异常
            # 把整行落库带没 (旧行为: 请求在用量页完全不可见)
            try:
                data = response.json()
            except Exception:
                data = {}
        else:
            data = response.json()
        usage = data.get("usage", {})
        group_id = _extract_group_id(requested_model)
        actual_model = _resolve_actual_model(
            channel, requested_model, fallback_model=data.get("model", "")
        )

        # P0-3 follow-up: 解析 cached_tokens (OpenAI + Anthropic 风格)
        cached_input_tokens, cache_read_input_tokens, cache_creation_input_tokens = (
            _parse_cache_tokens(usage)
        )

        # V6.x: 解析思考 token (观察关思考评估, 见 docs/thinking-control-plan.md)
        reasoning_tokens = _parse_reasoning_tokens(usage)

        # V4.8.5: 估算单次请求费用 (激活成本告警 / 周报 / 看板省钱量化)
        cost_estimate = _estimate_cost(
            channel, actual_model,
            usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0),
            cached_input_tokens, cache_read_input_tokens, cache_creation_input_tokens,
        )

        # V6.0 Phase 2: 标价轨 (官方标价口径, 量化免费/订阅渠道的节省)
        list_cost_estimate = _estimate_list_cost(
            actual_model,
            usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0),
        )

        # V6.18 (2026-10-22): 失败请求补分类 — 旧行为 error_type/error_code/
        # error_msg 全空 (看板看不到归类)。与流式路径同构走 classify()。
        _error_msg = _error_type = _error_code = None
        _needs_human = False
        if _is_failure:
            from gateway.error_classifier import classify
            _info = classify(response.status_code, _safe_response_text(response), None)
            _error_msg = _info.error_msg
            _error_type = _info.category.value
            _error_code = _info.error_code
            _needs_human = _info.needs_human

        # 创建异步任务写入数据库
        # 修复 V4.6.4: 用 asyncio.create_task 替代 asyncio.get_event_loop().create_task
        # 之前: get_event_loop() 在 Python 3.12 + uvicorn 多 worker 场景下可能返回错的 loop 或 RuntimeError
        # 现在: 直接用 asyncio.create_task (Python 3.10+ 推荐)
        # V6.5 S7: _spawn 登记进 _pending_tasks, 关停时可 drain (原裸 create_task
        # 不保存引用, lifespan dispose 前未等待 → 重启瞬间用量日志丢失)
        try:
            task = _spawn(
                _write_usage_log(
                    channel_id=channel.get("id"),
                    account_id=channel.get("account_id"),
                    model=actual_model,
                    input_tokens=usage.get("prompt_tokens", 0),
                    output_tokens=usage.get("completion_tokens", 0),
                    status_code=response.status_code,
                    latency_ms=latency_ms,
                    group_id=group_id,
                    cached_input_tokens=cached_input_tokens,
                    cache_read_input_tokens=cache_read_input_tokens,
                    cache_creation_input_tokens=cache_creation_input_tokens,
                    reasoning_tokens=reasoning_tokens,
                    caller_id=caller_id,
                    caller_key_id=caller_key_id,
                    cost_estimate=cost_estimate,
                    # V6.0 Phase 2: 标价轨 (成本审计, 节省 = 标价 - 实付)
                    list_cost_estimate=list_cost_estimate,
                    # V6.18: 失败分类 + 失败链 (本跳之前已失败的跳)
                    error_msg=_error_msg,
                    error_type=_error_type,
                    error_code=_error_code,
                    needs_human=_needs_human,
                    failed_channels=failed_channels,
                )
            )
            # V4.6.4: 添加回调, task 失败时 log 错误 (之前静默)
            task.add_done_callback(_log_task_result)
        except RuntimeError as e:
            # 没有 running loop (不可能在 FastAPI handler 里, 但兜底)
            logger.warning(f"V4.6.4: asyncio.create_task 失败, 跳过本次 usage_log")
    except Exception as e:
        # audit §E: 原 `pass` 会把用量链的名字错误 (NameError/AttributeError)
        # 静默吞掉 → 看板/周报整链断且不可见。解析失败多为上游响应体非 JSON
        # (预期), 保持 warning 级别但带堆栈可见。
        logger.warning(
            "usage_log 预处理失败 (用量不入库): channel=%s model=%s err=%r",
            channel.get("name"), requested_model, e,
        )


def _safe_response_text(response) -> str:
    """V6.18: 安全取响应体文本 — 失败响应体可能非 UTF-8 或已被消费, 不能抛。"""
    try:
        return response.text
    except Exception:
        return ""


def _log_task_result(task: asyncio.Task) -> None:
    """V4.6.4: create_task 失败回调 — 让 _write_usage_log 异常可见"""
    try:
        exc = task.exception()
        if exc:
            logger.warning(f"用量日志写入失败 (task 异常): {exc}")
    except asyncio.CancelledError:
        pass


async def _write_usage_log(
    channel_id: int | None,
    account_id: int | None,
    model: str,
    input_tokens: int,
    output_tokens: int,
    status_code: int,
    latency_ms: int,
    group_id: str | None = None,
    cached_input_tokens=None,
    cache_read_input_tokens=None,
    cache_creation_input_tokens=None,
    reasoning_tokens: Optional[int] = None,
    caller_id: int | None = None,
    caller_key_id: int | None = None,
    cost_estimate: Optional[float] = None,
    list_cost_estimate: Optional[float] = None,
    error_msg: Optional[str] = None,
    error_type: Optional[str] = None,
    error_code: Optional[str] = None,
    needs_human: Optional[bool] = None,
    first_token_ms: Optional[int] = None,
    failed_channels: Optional[list] = None,
):
    """写入用量日志到数据库

    Phase 3.A: group_id 参数
    - 精确模型路由时为 None
    - 组路由时为 "tier:xxx" / "scene:xxx"
    - 供 Dashboard 命中率聚合 GROUP BY group_id, model

    V4.8: caller_id 参数 (多用户计量)
    - NULL = legacy 数据 / 未鉴权请求
    - 非 NULL = users.id (middleware 透传)

    V4.8.1: caller_key_id 参数 (多 key label 下钻)
    - NULL = legacy / 未鉴权 / 单 key 模式
    - 非 NULL = api_keys.id (middleware 透传)

    V4.8.5: cost_estimate 参数 (单次请求估算费用, 元)
    - NULL = 价格未找到 / 999 兜底价场景
    - 非 NULL = 按 _estimate_cost 算出的费用, 激活 v44_alerts 周环比告警 + 看板省钱量化

    V6.0 Phase 2: list_cost_estimate 参数 (官方标价口径, 元)
    - NULL = 该模型标价未知 (registry list_*_price 为空)
    - 非 NULL = 按 _estimate_list_cost 算出的标价费用, 与 cost_estimate 配对算节省

    V6.x: error_msg/error_type/error_code/needs_human 参数 (上游失败落库)
    - NULL = 成功请求 (历史行为不变)
    - 非 NULL = 失败时从 classify 结果填入, 激活 usage_logs V4.9 错误列

    V6.18 (2026-10-22): failed_channels 参数 (JSON array)
    - NULL = 本跳之前没有失败跳 (首次尝试)
    - 非 NULL = 本次请求在到达本跳之前已失败的渠道列表 (routes.py 层累积)
      → 终态那行带完整失败链, 看板可下钻"断在哪一跳"
    """
    try:
        from db.engine import async_session_factory
        from db.models import UsageLog

        # V6.5 (2026-09-16): sqlite 并发写 SQLITE_BUSY (database is locked) 时
        # 短重试 (每次新 session, 避免 rollback 后对象态问题). 之前异常被吞掉 →
        # 这类拒绝在 usage_logs 不可见, 只有 cooldown_events 有记录.
        last_err: Exception | None = None
        for _attempt in range(3):
            try:
                async with async_session_factory() as session:
                    log = UsageLog(
                        channel_id=channel_id,
                        account_id=account_id,
                        model=model,
                        group_id=group_id,
                        caller_id=caller_id,
                        key_id=caller_key_id,
                        input_tokens=input_tokens,
                        output_tokens=output_tokens,
                        status_code=status_code,
                        latency_ms=latency_ms,
                        # P0-3 follow-up: 3 个 cache token 字段
                        cached_input_tokens=cached_input_tokens,
                        cache_read_input_tokens=cache_read_input_tokens,
                        cache_creation_input_tokens=cache_creation_input_tokens,
                        # V6.x: 思考 token (观察关思考评估)
                        reasoning_tokens=reasoning_tokens,
                        # V6.10: 流式首 token 到达延迟 (TTFT), NULL=非流式/错误流/旧数据
                        first_token_ms=first_token_ms,
                        # V4.8.5: 估算费用 (激活成本告警 / 周报 / 看板省钱量化)
                        cost_estimate=cost_estimate,
                        # V6.0 Phase 2: 官方标价口径 (成本审计, 节省 = 标价 - 实付)
                        list_cost_estimate=list_cost_estimate,
                        # V6.x: 上游失败落库 (流式 4xx/5xx 无 usage 时补一行错误记录)
                        error_msg=error_msg,
                        error_type=error_type,
                        error_code=error_code,
                        needs_human=bool(needs_human) if needs_human is not None else False,
                        # V6.18: 失败链 (本跳之前已失败的跳) — 看板可下钻
                        failed_channels=failed_channels,
                    )
                    session.add(log)
                    await session.commit()
                return
            except Exception as e:
                last_err = e
                if "database is locked" in str(e) and _attempt < 2:
                    await asyncio.sleep(0.05 * (_attempt + 1))
                    continue
                raise
    except Exception as e:
        logger.warning(f"用量日志写入失败: {last_err if last_err is not None else e}")


DIGEST_HUMAN_CAP = 4000     # 单条人类 user 消息 / 最后 assistant 文本截断
DIGEST_RESP_CAP = 5000      # 响应最终 content 截断
DIGEST_REASON_CAP = 2500    # 响应 reasoning 截断
DIGEST_MAX_HUMANS = 2       # 摘要保留最后 N 条人类 user 消息


def _digest_flatten_content(content) -> str:
    """message.content → 纯文本 (str / list[text|image...] / tool_result)."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, str):
                parts.append(p)
            elif isinstance(p, dict):
                if isinstance(p.get("text"), str):
                    parts.append(p["text"])
                elif p.get("type") == "tool_result":
                    parts.append(_digest_flatten_content(p.get("content")))
        return "\n".join(x for x in parts if x)
    return str(content)


def _digest_is_human_user(text: str) -> bool:
    """区分真实人类 user 消息 vs 客户端注入的 <system-reminder> 工具结果块."""
    s = text.lstrip()
    if not s:
        return False
    return not s.startswith(("<system-reminder>", "<environment>"))


def _request_digest(body: bytes, resolved_model: str = "") -> dict | None:
    """从完整 request body 提取人类 prompt / 计数摘要 (body 截断前)."""
    try:
        body_dict = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(body_dict, dict):
        return None
    messages = body_dict.get("messages") or []
    n_tool = n_tool_calls = 0
    n_human_user = 0
    human_users = []
    last_assistant_text = ""
    system_head = ""
    for idx, m in enumerate(messages):
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        text = _digest_flatten_content(m.get("content"))
        if role == "system" and not system_head:
            system_head = text[:200]
        elif role == "user" and _digest_is_human_user(text):
            n_human_user += 1
            human_users.append({"idx": idx, "text": text[:DIGEST_HUMAN_CAP]})
        elif role == "assistant":
            if m.get("tool_calls"):
                n_tool_calls += 1
            if text.strip():
                last_assistant_text = text[:DIGEST_HUMAN_CAP]
        elif role == "tool":
            n_tool += 1
    tools_def = body_dict.get("tools")
    return {
        "model": body_dict.get("model") or "",
        "resolved_model": resolved_model,
        "n_messages": len(messages),
        "n_human_user": n_human_user,
        "n_tool": n_tool,
        "n_tool_calls": n_tool_calls,
        "n_tools_defined": len(tools_def) if isinstance(tools_def, list) else 0,
        "stream": bool(body_dict.get("stream")),
        "system_head": system_head,
        "human_users": human_users[-DIGEST_MAX_HUMANS:],
        "last_assistant_text": last_assistant_text,
    }


def _response_digest(resp_bytes: bytes | None) -> dict:
    """从完整响应字节 (JSON 或 SSE 流) 提取最终 content / reasoning / 元信息."""
    if not resp_bytes:
        return {}
    text = resp_bytes.decode("utf-8", errors="replace")
    stripped = text.lstrip()
    if stripped.startswith("{"):
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            obj = None
        if isinstance(obj, dict) and "choices" in obj:
            ch = (obj.get("choices") or [{}])[0]
            if not isinstance(ch, dict):
                ch = {}
            msg = ch.get("message") or {}
            if not isinstance(msg, dict):
                msg = {}
            tcs = [
                (tc.get("function") or {}).get("name")
                for tc in (msg.get("tool_calls") or [])
                if isinstance(tc, dict)
            ]
            content = _digest_flatten_content(msg.get("content"))
            reasoning = msg.get("reasoning_content")
            reasoning = reasoning if isinstance(reasoning, str) else ""
            return {
                "kind": "json",
                "model": obj.get("model") or "",
                "finish_reason": ch.get("finish_reason"),
                "content": content[:DIGEST_RESP_CAP],
                "content_len": len(content),
                "reasoning": reasoning[:DIGEST_REASON_CAP],
                "reasoning_len": len(reasoning),
                "tool_calls": [n for n in tcs if n][:10],
                "usage": obj.get("usage") if isinstance(obj.get("usage"), dict) else {},
            }
    # SSE: 逐 `data:` 行累加 delta (OpenAI choices / Anthropic content_block_delta)
    content_parts, reason_parts, tool_names = [], [], []
    finish_reason = None
    model = ""
    usage: dict = {}
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            obj = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("model"):
            model = obj["model"]
        if isinstance(obj.get("usage"), dict) and obj["usage"]:
            usage = obj["usage"]
        for ch in obj.get("choices") or []:
            if not isinstance(ch, dict):
                continue
            if ch.get("finish_reason"):
                finish_reason = ch["finish_reason"]
            d = ch.get("delta")
            if isinstance(d, dict):
                if isinstance(d.get("content"), str):
                    content_parts.append(d["content"])
                r = d.get("reasoning_content") or d.get("reasoning")
                if isinstance(r, str):
                    reason_parts.append(r)
                for tc in d.get("tool_calls") or []:
                    if isinstance(tc, dict):
                        nm = (tc.get("function") or {}).get("name")
                        if nm:
                            tool_names.append(nm)
        if obj.get("type") == "content_block_delta":
            d = obj.get("delta") or {}
            if isinstance(d, dict):
                if isinstance(d.get("text"), str):
                    content_parts.append(d["text"])
                if isinstance(d.get("thinking"), str):
                    reason_parts.append(d["thinking"])
        elif obj.get("type") == "message_delta":
            fr = (obj.get("delta") or {}).get("stop_reason")
            if fr:
                finish_reason = fr
    if not (model or finish_reason or usage or content_parts or reason_parts or tool_names):
        return {}
    content = "".join(content_parts)
    reasoning = "".join(reason_parts)
    return {
        "kind": "sse",
        "model": model,
        "finish_reason": finish_reason,
        "content": content[:DIGEST_RESP_CAP],
        "content_len": len(content),
        "reasoning": reasoning[:DIGEST_REASON_CAP],
        "reasoning_len": len(reasoning),
        "tool_calls": tool_names[:10],
        "usage": usage,
    }


def _prompt_digest(request_body: bytes, response_bytes, resolved_model: str = "") -> str:
    """提示词摘要 (JSON str) — 仅截断请求写入, 体积 ≤ ~24KB, 恒合法 JSON."""
    req = _request_digest(request_body, resolved_model)
    if req is None:
        return ""
    digest = {"v": 1, "request": req, "response": _response_digest(response_bytes)}
    return json.dumps(digest, ensure_ascii=False)


def _schedule_transcript_log(
    channel, request_body, response, requested_model="",
    caller_id=None, caller_key_id=None,
    stream_status=None, stream_body=None,
):
    """V4.9.3: fire-and-forget 写 request_transcripts 表

    记录发给上游的 request body (注入后) + 上游响应 body,
    用于排查 "缓存注入是否导致降智" — 对比开/关 cache 的输出质量。
    失败不影响主流程 (pass)。
    """
    try:
        max_len = settings.transcript_log_max_body
        # 请求 body (注入后的, 即真正发给上游的)
        req_text = request_body.decode("utf-8", errors="replace")[:max_len]
        # 响应 body (完整字节留作摘要提取, 截断只作用于落库文本)
        if stream_body is not None:
            resp_full = stream_body
            resp_text = resp_full.decode("utf-8", errors="replace")[:max_len]
            status_code = stream_status
        elif response is not None:
            resp_full = response.content if response.content else b""
            resp_text = response.text[:max_len] if response.text else ""
            status_code = response.status_code
        else:
            resp_full = b""
            resp_text = ""
            status_code = stream_status or 0

        # V6.x (2026-12-26): 截断行提取提示词摘要 (完整 body 截断前解析) —
        # 旗舰长 agent 请求 100% 超 50k, 摘要保住人类 user 消息与响应最终内容
        resolved_model = _resolve_actual_model(channel, requested_model)
        digest = ""
        if len(request_body) > max_len or len(resp_full) > max_len:
            digest = _prompt_digest(request_body, resp_full, resolved_model)

        loop = asyncio.get_running_loop()
        # V6.x (2026-10-23): 消息骨架 — request_body 截断对图片重的请求会吃光
        # 预算, 消息结构看不到 (minimax 2013 取证实证), 骨架保取证。
        # V6.23k (2026-12-05): 全状态都写 (不只非 200) — 骨架同时是 P3 用量信号
        # 源 (多轮深度/工具失败率), 只写给失败请求的话成功请求零信号 (生产
        # 2026-12-05 实测 96% body 截断不可解析)。携带解析后模型 (组路由时
        # requested_model 是 tier:xxx, 无法按模型聚)。
        skeleton = _message_skeleton(
            request_body,
            # V6.23k.1: _resolve_actual_model (V4.6.5 正规路径) — 组路由用
            # channel["_registry_model"] (规范 model_id), 精确路由用
            # requested_model。首版用 _actual_model 是 legacy 字段 (V4.6.5 起
            # 组路由不再注入), 实测落到 m~tier:flagship 组名 (2026-12-06 00:49)。
            resolved_model=resolved_model,
        )
        task = _spawn(_write_transcript_log(
            channel_id=channel.get("id"),
            model=requested_model,
            request_body=req_text,
            response_body=resp_text,
            status_code=status_code,
            caller_id=caller_id,
            caller_key_id=caller_key_id,
            message_skeleton=skeleton,
            prompt_digest=digest,
        ))
        task.add_done_callback(_log_task_result)
    except Exception as e:
        # audit §E: 原 `pass` 静默; 转录失败不影响主流程但需可见
        logger.warning("transcript 预处理失败 (转录不入库): channel=%s err=%r", channel.get("name"), e)


async def _write_transcript_log(
    channel_id, model, request_body, response_body,
    status_code, caller_id=None, caller_key_id=None, message_skeleton=None,
    prompt_digest=None,
):
    """V4.9.3: 异步写入 request_transcripts 表"""
    try:
        from db.engine import async_session_factory
        from db.models import RequestTranscript
        async with async_session_factory() as session:
            log = RequestTranscript(
                channel_id=channel_id,
                model=model,
                request_body=request_body,
                response_body=response_body,
                status_code=status_code,
                caller_id=caller_id,
                key_id=caller_key_id,
                message_skeleton=message_skeleton,
                prompt_digest=prompt_digest or None,
            )
            session.add(log)
            await session.commit()
    except Exception as e:
        logger.warning(f"转录日志写入失败: {e}")


def _extract_stream_usage(tail_bytes: bytes) -> dict | None:
    """P0-1: 从 SSE 流的尾部字节提取 usage 对象

    OpenAI 风格: 流末尾在 [DONE] 前发一个 data: {"usage": {...}, ...} chunk
    Anthropic 风格: message_delta 事件的 usage 字段
    兼容两种, 扫描所有 `data: ` 行, 取最后一个含 usage 的 JSON。

    Returns: usage dict 或 None (没找到 / 解析失败)
    """
    try:
        text = tail_bytes.decode("utf-8", errors="ignore")
    except Exception:
        return None

    last_usage = None
    last_model = None
    # 逐行扫描 `data: {...}` 行
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            obj = json.loads(payload)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(obj, dict):
            continue
        # 记下最后一个出现的 model (OpenAI 把 model 放在每个 chunk)
        if obj.get("model"):
            last_model = obj["model"]
        # OpenAI: 顶层 usage; Anthropic: message_delta.usage
        usage = obj.get("usage")
        if isinstance(usage, dict):
            last_usage = usage
    if last_usage is None:
        return None
    # 附带 model (若 usage 里没有, 用扫描到的最后一个 model)
    if last_model and "model" not in last_usage:
        last_usage["_stream_model"] = last_model
    return last_usage


def _schedule_stream_usage_log(
    channel: dict, status_code: int, latency_ms: int,
    requested_model: str, tail_bytes: bytes,
    caller_id: Optional[int] = None,
    caller_key_id: Optional[int] = None,
    first_token_ms: Optional[int] = None,
    failed_channels: Optional[list] = None,
):
    """P0-1: 从 streaming 尾部缓冲提取 usage 并记录 (fire-and-forget)

    与 _schedule_usage_log 对应, 但输入是原始 SSE 尾部字节而非完整 response。
    V4.8: caller_id 透传到 _write_usage_log
    V4.8.1: caller_key_id 透传到 _write_usage_log
    V6.10: first_token_ms (TTFT) 透传; 错误流/未捕获为 None
    V6.18: failed_channels 透传 (本跳之前已失败的跳)
    """
    try:
        usage = _extract_stream_usage(tail_bytes)
        if usage is None:
            # V6.x: 失败请求落库 — 上游 4xx/5xx 无 usage 时 (如 deepseek 400
            # CONTEXT_WINDOW_EXCEEDED), tail 缓冲里是错误体而非 SSE, 补一行
            # tokens=0 的 usage_logs 记录, 让错误可统计 (此前这类请求完全不可见)。
            if status_code >= 400:
                body_text = tail_bytes.decode("utf-8", errors="replace")
                from gateway.error_classifier import classify
                info = classify(status_code, body_text)
                group_id = _extract_group_id(requested_model)
                try:
                    loop = asyncio.get_running_loop()
                    task = _spawn(
                        _write_usage_log(
                            channel_id=channel.get("id"),
                            account_id=channel.get("account_id"),
                            # 失败请求无上游 model 字段, 用请求侧解析
                            model=_resolve_actual_model(channel, requested_model),
                            input_tokens=0,
                            output_tokens=0,
                            status_code=status_code,
                            latency_ms=latency_ms,
                            group_id=group_id,
                            caller_id=caller_id,
                            caller_key_id=caller_key_id,
                            first_token_ms=first_token_ms,
                            error_msg=info.error_msg,
                            error_type=info.category.value,
                            error_code=info.error_code,
                            needs_human=info.needs_human,
                            # V6.18: 失败链 (本跳之前已失败的跳)
                            failed_channels=failed_channels,
                        )
                    )
                    task.add_done_callback(_log_task_result)
                except RuntimeError as e:
                    logger.warning(
                        f"[P0-1] stream 失败落库 create_task 失败: {e}, 跳过"
                    )
                return
            # 上游未返回 usage (部分 provider stream 不带 usage), 跳过
            logger.debug(
                f"[P0-1] stream 未提取到 usage, channel={channel.get('name')}, "
                f"requested={requested_model}"
            )
            return

        group_id = _extract_group_id(requested_model)
        # 流式没有完整 response.json(), fallback_model 用扫描到的 _stream_model
        fallback_model = usage.pop("_stream_model", "") or ""
        actual_model = _resolve_actual_model(
            channel, requested_model, fallback_model=fallback_model
        )

        cached_input_tokens, cache_read_input_tokens, cache_creation_input_tokens = (
            _parse_cache_tokens(usage)
        )

        # V6.x: 解析思考 token (观察关思考评估, 见 docs/thinking-control-plan.md)
        reasoning_tokens = _parse_reasoning_tokens(usage)

        # OpenAI: prompt_tokens / completion_tokens
        # Anthropic (message_delta): input_tokens / output_tokens (注: 流式可能只有 output_tokens)
        input_tokens = usage.get("prompt_tokens") or usage.get("input_tokens") or 0
        output_tokens = usage.get("completion_tokens") or usage.get("output_tokens") or 0

        # V4.8.5: 估算单次请求费用 (激活成本告警 / 周报 / 看板省钱量化)
        cost_estimate = _estimate_cost(
            channel, actual_model,
            input_tokens, output_tokens,
            cached_input_tokens, cache_read_input_tokens, cache_creation_input_tokens,
        )

        # V6.0 Phase 2: 标价轨 (官方标价口径, 量化免费/订阅渠道的节省)
        list_cost_estimate = _estimate_list_cost(actual_model, input_tokens, output_tokens)

        # P0-1: 对齐 V4.6.4 修复 — 用 get_running_loop() 替代 get_event_loop()
        # get_event_loop() 在 Python 3.12 + uvicorn 多 worker 下可能返回错的 loop 或 RuntimeError
        try:
            loop = asyncio.get_running_loop()
            task = _spawn(
                _write_usage_log(
                    channel_id=channel.get("id"),
                    account_id=channel.get("account_id"),
                    model=actual_model,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    status_code=status_code,
                    latency_ms=latency_ms,
                    group_id=group_id,
                    cached_input_tokens=cached_input_tokens,
                    cache_read_input_tokens=cache_read_input_tokens,
                    cache_creation_input_tokens=cache_creation_input_tokens,
                    reasoning_tokens=reasoning_tokens,
                    caller_id=caller_id,
                    caller_key_id=caller_key_id,
                    first_token_ms=first_token_ms,
                    cost_estimate=cost_estimate,
                    # V6.0 Phase 2: 标价轨 (官方标价口径, 量化免费/订阅渠道节省)
                    list_cost_estimate=list_cost_estimate,
                )
            )
            task.add_done_callback(_log_task_result)
        except RuntimeError as e:
            logger.warning(f"[P0-1] stream asyncio.create_task 失败: {e}, 跳过本次 usage_log")
    except Exception as e:
        # audit §E: 原 `pass` 静默吞掉流式用量链错误 (同 _schedule_usage_log)
        logger.warning(
            "stream usage_log 预处理失败 (用量不入库): channel=%s model=%s err=%r",
            channel.get("name"), requested_model, e,
        )


def _schedule_alert(channel: dict, response: httpx.Response):
    """Phase 2E: 上游错误时触发告警 (fire-and-forget, 不阻塞响应)

    触发条件: 5xx (上游挂) + 401/403 (key 失效)
    不触发: 200 (成功) / 4xx 业务错误 (如 400 prompt error) / 429 (rate limit, 临时的)

    Phase 3 (#3): throttle key = "{channel_name}:{status}"
    - 同 channel + 同 status 60s 内只发 1 次告警
    - 防止硅基流动 1 key 反复 401 时飞书刷屏

    Args:
        channel: 渠道信息 (含 name)
        response: 上游响应
    """
    status = response.status_code
    channel_name = channel.get("name", "?")
    # 提取错误信息 (前 200 字符)
    try:
        err_body = response.text[:200]
    except Exception:
        err_body = "<unreadable>"

    msg = (
        f"[AIMC 网关告警] 上游 {channel_name} 返回 {status}\n"
        f"模型: {channel.get('model', '?')}\n"
        f"错误: {err_body}"
    )
    # throttle key: 同 channel + 同 status 共用, 不同 status (401 vs 500) 独立告警
    throttle_key = f"{channel_name}:{status}"
    try:
        loop = asyncio.get_running_loop()
        _spawn(
            _send_alert_async(msg, key=throttle_key)
        )
    except RuntimeError:
        # 没 event loop (e.g. 关闭时), 同步发
        logger.warning(f"[alerter fallback] {msg}")
    except Exception as e:
        # V4.6.4: 静默错误 — 之前 _schedule_alert 失败完全没 log
        logger.warning(f"V4.6.4: _schedule_alert task 调度失败: {e}")


async def _schedule_alert_with_info(channel: dict, error_info) -> None:
    """V4.9: needs_human=True 的错误触发告警 (quota/auth/model_unsupported)

    跟 _schedule_alert 区别:
    - throttle key 含 error_type, 同 channel + 同 error_type 1 小时静默
    - message 带错误详情 (code + msg + needs_human 提示)
    - 场景: 余额不足 / key 失效 / 模型不支持, 都需要人工介入
    """
    from gateway.error_classifier import ErrorInfo
    channel_name = channel.get("name", "?")
    msg = (
        f"[AIMC 需人工干预] {channel_name} {error_info.category.value}\n"
        f"账号: {channel.get('account_name', '?')}\n"
        f"错误码: {error_info.error_code or '-'}\n"
        f"错误: {error_info.error_msg[:200] or '-'}\n"
        f"操作: dashboard '#pending' tab 确认 / 禁用 / 充值"
    )
    throttle_key = f"needs_human:{channel_name}:{error_info.category.value}"
    try:
        loop = asyncio.get_running_loop()
        _spawn(
            _send_alert_with_silence(msg, key=throttle_key, silence_seconds=3600)
        )
    except RuntimeError:
        logger.warning(f"[alerter fallback needs_human] {msg}")
    except Exception as e:
        logger.warning(f"_schedule_alert_with_info 调度失败: {e}")


async def _send_alert_with_silence(message: str, key: str | None = None, silence_seconds: float = 3600):
    """异步调 alerter.send_alert, 带自定义静默窗口"""
    try:
        from intelligence.alerter import send_alert
        await send_alert(message, key=key, silence_seconds=silence_seconds)
    except Exception as e:
        logger.warning(f"告警发送失败: {e}")


async def _send_alert_async(message: str, key: str | None = None):
    """异步调 alerter.send_alert, 失败不阻塞

    Args:
        message: 告警文本
        key: throttle key (Phase 3 #3), 透传给 send_alert
    """
    try:
        from intelligence.alerter import send_alert
        await send_alert(message, key=key)
    except Exception as e:
        logger.warning(f"告警发送失败: {e}")
