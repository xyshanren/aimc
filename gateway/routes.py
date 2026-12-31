"""网关 API 端点定义

提供 OpenAI 兼容接口：
- /v1/chat/completions
- /v1/models
- /health
"""

import json
import logging
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from gateway.proxy import forward_request
from gateway.router import route_engine
from config import settings

logger = logging.getLogger(__name__)

router = APIRouter()


def _finalize_failure_response(response, failed_channels: list):
    """终态失败响应: 注入失败链 + 语义改写 + 诊断响应头。

    V4.8.7 P7: 失败链注入响应体 (parsed["error"]["failed_channels"]) 与
    X-AIMC-Failed-Channels 头, 让调用方定位余额不足/参数不支持的渠道。

    V6.7 (2026-09-17): 终态 429 语义改写 — 上游把共享池 TPM 限流标成
    code=insufficient_quota (sensenova/modelscope 实证) 时, 客户端 (ZCode)
    会判 retryable=false 直接终止回合。语义是限流的错误体改写成
    rate_limit_error (保留原始 message 供诊断), 让客户端走正常重试;
    Retry-After 给出建议等待秒数。

    V6.18 (2026-10-22): 抽成模块级函数 — 候选用尽回放最后失败响应时复用。
    """
    try:
        content = response.body
        parsed = json.loads(content)
    except Exception:
        parsed = {"error": {"message": "Upstream error", "type": "upstream_error"}}
    if isinstance(parsed, dict) and "error" in parsed:
        parsed["error"]["failed_channels"] = failed_channels
    _rewrote_rate_limit = False
    if response.status_code == 429 and isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
        from gateway.error_classifier import _RATE_LIMIT_HINT
        _err = parsed["error"]
        _hay = (
            f"{_err.get('code') or ''} {_err.get('type') or ''} "
            f"{_err.get('message') or ''}"
        )
        if str(_err.get("code")) == "insufficient_quota" and _RATE_LIMIT_HINT.search(_hay):
            _err["code"] = "rate_limit_exceeded"
            _err["type"] = "rate_limit_error"
            _rewrote_rate_limit = True
    new_headers = dict(response.headers)
    # V6.5 (production-review S1): 复制的 headers 带原响应的 content-length
    # (及 hop-by-hop 头), 注入 failed_channels 后 body 变长而 starlette 检测到
    # 已有 content-length 不再重算 → 声明长度 < 实际长度, h11 断连或客户端
    # 截断 JSON (本机实证: 声明 25B / 实际 351B)。构造新响应前必须剥掉。
    for _h in ("content-length", "transfer-encoding", "connection"):
        new_headers.pop(_h, None)
    new_headers["X-AIMC-Failed-Channels"] = json.dumps(failed_channels, ensure_ascii=True)
    # V4.9: 加 X-AIMC-Last-Error-Type + Last-Error-Code, 客户端无需 parse JSON
    if failed_channels:
        last = failed_channels[-1]
        new_headers["X-AIMC-Last-Error-Type"] = last.get("error_type") or "unknown"
        if last.get("error_code"):
            new_headers["X-AIMC-Last-Error-Code"] = str(last["error_code"])
        # 如果最后失败 needs_human, 加 Retry-After 提示人工
        if last.get("needs_human"):
            new_headers["Retry-After"] = "3600"
    if _rewrote_rate_limit:
        new_headers.setdefault("Retry-After", "30")
    return JSONResponse(
        status_code=response.status_code,
        content=parsed,
        headers=new_headers,
    )


def _failover_next_action(category_value, attempt, max_retries,
                          total_hops, hard_cap):
    """V6.x quota-hop 不烧预算 (2026-11-01): 失败跳的 failover 预算决策 (纯函数)。

    - "free":   quota_exhausted 类失败 — 确定性失败 (渠道配额耗尽不会因等待
                自愈), 换道不消耗 retry 预算; 撞 hard_cap 时转 final (防御,
                正常由 exclude_pairs + 桶隔离先耗尽候选)。
    - "budget": 其余 retryable 失败 (5xx/限流/网络类), 消耗一次预算。
    - "final":  预算耗尽 → 落到终态响应 (V6.18 真因回放语义)。

    上下文 (生产 2026-11-01): minimax 周限额缺位期, modelscope 日额首次触顶
    的漏出窗内, 2 跳烧完于付费兜底前, 一批客户端可见 429。
    """
    if category_value == "quota_exhausted":
        return "free" if total_hops < hard_cap else "final"
    if attempt < max_retries:
        return "budget"
    return "final"


@router.get("/health")
async def health_check():
    """健康检查探针"""
    return {"status": "ok", "service": "aimc"}


@router.get("/v1/models")
async def list_models(include_models: bool = False):
    """V4.6.4+: 列出可用模型 (OpenAI SDK 兼容)

    默认模式 (用户偏好):
    - 只返回 group (每个 group 当成 OpenAI model)
    - OpenAI SDK 严格模式接受 tier:xxx, 不再 "model not found"
    - agent / DSH / 任何 OpenAI 客户端直接用 tier:flagship / scene:code 等

    Query 参数:
    - include_models=true: 同时返回精确 model (admin / 调试用)
      URL: /v1/models?include_models=true

    之前 (V4.6.3 之前): 只返回精确 model, agent 调 tier:xxx 报 "model not in list"

    响应:
    {
      "object": "list",
      "data": [
        {"id": "tier:flagship", "object": "model", "owned_by": "aimc",
         "aimc_metadata": {"type": "group", "tier": "T1", "members": [...], ...}},
        {"id": "deepseek-v4-pro", "object": "model", "owned_by": "deepseek",
         "aimc_metadata": {"type": "model", "tier": "T1", ...}},  # include_models=true 时
      ],
      "data_groups": [...],  # 兼容旧字段 (dashboard 用)
    }
    """
    return {
        "object": "list",
        "data": route_engine.get_models_for_openai_sdk(include_models=include_models),
        "data_groups": route_engine.get_groups_with_metadata(),  # 兼容旧字段
        "include_models": include_models,
    }


@router.get("/v1/models/{model_id}")
async def get_model(model_id: str):
    """V4.9.7: 单模型/单组详情 (OpenAI GET /v1/models/{id} 兼容)

    之前只有列表端点, 客户端探测 tier:strong 等组 id 时 404, 会误判模型不存在
    而静默切走. 复用 list_models 数据源, 命中组或精确 model 均返回 200.
    """
    for item in route_engine.get_models_for_openai_sdk(include_models=True):
        if item.get("id") == model_id:
            return item
    return JSONResponse(
        status_code=404,
        content={"error": {
            "message": f"The model '{model_id}' does not exist",
            "type": "invalid_request_error",
            "code": "model_not_found",
        }},
    )


def check_key_group_allowed(model: str, allowed_groups, engine) -> str | None:
    """V6.11: key 级组白名单门禁。返回拒绝原因 (str) 或 None=放行。

    语义 (2026-09-22 拍板):
    - allowed_groups 为 None/空 → 不限 (存量 key 天然不受影响)
    - model 是已知组名 (tier:/scene: 以 model_groups 为准) → 必须在白名单内
    - 裸模型名 → 须属于 ≥1 个白名单组; 无组成员归属的模型默认拒绝
    - fallback 穿透不在此拦: 生产 7 组 fallback 链全沿成本阶梯向下且
      flagship/strong/vision 无入边 (2026-09-21 实证), 高成本组不可能被
      fallback 触达, 入口门禁即完备
    """
    if not allowed_groups:
        return None
    allowed_set = set(allowed_groups)
    if engine.is_known_group(model):
        if model in allowed_set:
            return None
        return f"key 无权使用组 {model} (允许的组: {sorted(allowed_set)})"
    member_groups = engine.groups_containing_model(model)
    if any(g in allowed_set for g in member_groups):
        return None
    if member_groups:
        return (
            f"模型 {model} 不属于任何允许的组 (所属组: {sorted(member_groups)}, "
            f"允许的组: {sorted(allowed_set)})"
        )
    return f"模型 {model} 无组成员归属, 白名单 key 默认拒绝 (允许的组: {sorted(allowed_set)})"


@router.post("/v1/chat/completions")
async def chat_completions(request: Request):
    """OpenAI 兼容的 chat completions 端点

    核心逻辑：
    1. 读取原始请求体
    2. 路由决策选择最优渠道
    3. 原样透传到上游（流式/非流式）
    """
    body = await request.body()
    _req_start = time.time()

    # 解析请求中的 model 字段（仅用于路由，不修改 body）
    try:
        body_json = json.loads(body)
    except json.JSONDecodeError:
        return JSONResponse(
            status_code=400,
            content={"error": {"message": "Invalid JSON body", "type": "invalid_request_error"}},
        )

    model = body_json.get("model", "")
    if not model:
        return JSONResponse(
            status_code=400,
            content={"error": {"message": "model field is required", "type": "invalid_request_error"}},
        )

    # V6.x (2026-12-31): sensenova-decision 是决策协议模型 (POST /v1/systemone),
    # 不是 chat 模型。放它进 chat 路由会打到决策渠道的 /chat/completions → 404 →
    # 误冷却该渠道账号; 前置 400 指路 (见 sensenova-decision-plan.md §2.2)
    if model == "sensenova-decision":
        return JSONResponse(
            status_code=400,
            content={"error": {
                "message": (
                    "sensenova-decision 不支持 /v1/chat/completions, "
                    "请调用 POST /v1/systemone"
                ),
                "type": "invalid_request_error",
                "code": "use_systemone_endpoint",
            }},
        )

    # V6.11: key 级组白名单门禁 (api_keys.allowed_groups; NULL/空=不限)
    # - admin key 与 legacy 单 key 不受限 (allowed_groups 均为 None)
    # - 30s key 缓存语义与 revoke 一致, 白名单变更最迟 30s 生效
    _deny_reason = check_key_group_allowed(
        model,
        getattr(request.state, "caller_allowed_groups", None),
        route_engine,
    )
    if _deny_reason:
        logger.info("V6.11 key 组门禁拒绝: model=%s key_id=%s (%s)",
                    model, getattr(request.state, "caller_key_id", None), _deny_reason)
        return JSONResponse(
            status_code=403,
            content={"error": {
                "message": _deny_reason,
                "type": "permission_error",
                "code": "key_group_not_allowed",
            }},
        )

    # Phase 2.6: 解析 Agent 偏好 (extra_body.aimc_preferences)
    # 3 个字段: prefer_family / exclude_providers / max_input_price
    # 只对组路由生效 (精确模型路由 Phase 2 不实现)
    prefs = {}
    extra_body = body_json.get("extra_body") or {}
    if isinstance(extra_body, dict):
        aimc_prefs = extra_body.get("aimc_preferences") or {}
        if isinstance(aimc_prefs, dict):
            prefs = {
                k: v for k, v in aimc_prefs.items()
                if k in ("prefer_family", "exclude_providers", "max_input_price")
            }

    # 路由决策: select_channel (Phase 2.4 入口, 精确模型 + 模型组)
    # - "deepseek-chat" → 走原精确模型路由
    # - "tier:balanced" / "scene:code" → 走组路由 + fallback chain
    # P0-4 (2026-08-14): 路由前先 auto-refresh stale cache
    # - 避免 "db 改了必须 systemctl restart" 的运维陷阱
    # - TTL (默认 60s) + db mtime 监听, db 变更立即生效
    await route_engine._auto_refresh_if_stale()
    # P1-15 (2026-08-15): 组路由失败自动 failover
    # 场景: minimax TokenPlan 429 (quota 耗尽) / 上游 5xx 时,
    #       mark_failure (proxy 层) 后 router 会跳过 cooldown account,
    #       重新 select_channel 得到下一个候选, 重试
    # 限制:
    # - 最多 max_fallback_retries 次 (config.py, 默认 2)
    # - 精确模型路由 (非 tier:) 只试 1 次 (fallback 到聚合平台由 router 内部处理)
    # V6.7: 流式请求同样 failover (proxy 层错误体已缓冲, 见下方 retryable 分支)
    max_retries = settings.max_fallback_retries if model.startswith(("tier:", "scene:")) else 0

    # V4.8.7 P7: 收集重试链中每个失败的渠道, 最终注入响应头让调用方定位余额不足渠道
    failed_channels = []

    # V6.18 (2026-10-22): 本次请求已试过并失败的 (account_id, model) 组合。
    # 背景: 组路由的 400 参与 failover (routes.py:354), 但 400 = client_error
    # 不进 cooldown, 重选候选时同一条路仍是最优 → 同一渠道同一模型连撞 N 次
    # (生产 2026-10-22 实录: sensenova_official/lixiaoy + sensenova-6.8-flash-lite
    # 三跳全 400, 白烧 1.95s 后仍返回 400)。这里把已失败组合在本次请求内
    # 排除, 保证每跳必然换一条路。
    exclude_pairs: set = set()

    # V6.18 (2026-10-22): 记录最近一次上游失败响应 — 排除机制把候选用尽后
    # (select_channel 返 None) 回放它, 而不是合成 503。
    # 理由: 503 "No available channel" 会掩盖上游真因 (400 client_error 等),
    # 且 503 对客户端是可重试语义, 而 400 不可重试 — 合成 503 会让客户端
    # 对一个本不会自愈的请求反复重试。生产 2026-10-22 实录: 上游 400
    # (inference request is invalid) 透传 400 后 hermes 侧才切兜底链。
    last_failure_response = None

    # V6.x quota-hop 不烧预算 (2026-11-01): quota_exhausted 是确定性失败 (渠道
    # 配额耗尽不会因等待自愈), failover 换道不该消耗 retry 预算 — 否则 depletion
    # 期 (多渠道同时配额耗尽) 两跳就烧完, 客户端收到回放的 429 (生产 2026-11-01
    # 实录: minimax 周限额缺位期, modelscope 日额首次触顶的漏出窗内, 2 跳烧完
    # 于付费兜底前, 一批客户端可见 429)。attempt = 已耗预算跳数; quota 类失败只
    # 推进 total_hops 不推进 attempt; 终止保证 = exclude_pairs 逐跳排除 + 桶隔离
    # (候选有限 → 耗尽时 select 返 None → V6.18 回放), total_hops 硬帽兜底。
    attempt = 0
    total_hops = 0
    _hard_hop_cap = max_retries + 5
    while attempt <= max_retries and total_hops <= _hard_hop_cap:
        # P0-3 (2026-08-14): 传 messages 给 router, 让纯文本请求跳过 multimodal candidate
        if total_hops == 0:
            channel = route_engine.select_channel(model, prefs=prefs,
                                                  messages=body_json.get("messages"),
                                                  exclude_pairs=exclude_pairs)
        else:
            # 重试: 重新选 (cooldown account 已被 router 跳过)
            await route_engine._auto_refresh_if_stale()
            channel = route_engine.select_channel(model, prefs=prefs,
                                                  messages=body_json.get("messages"),
                                                  exclude_pairs=exclude_pairs)

        # V4.9.7: 浅拷贝隔离 per-request 路由字段 (_channel_model/_registry_*/_group_id)
        # select_channel 返回的是 _channels_cache 里的共享 dict, 并发请求会互相覆盖这些
        # 字段 (2026-09-02 实测: strong 请求残留 _channel_model=minimax-m3 后, 随后的
        # balanced 请求 body 被替换成 minimax-m3 发往上游). prices/quotas 等列表只读, 共享无碍
        if channel is not None:
            channel = dict(channel)

        if channel is None:
            # V6.18 (2026-10-22): 候选用尽 (被本次请求的失败排除集清空) →
            # 回放最后一次上游失败响应, 保留上游状态码与错误体 (真因不丢)。
            # 没有前序失败 (首跳就无候选) → 仍是 503 "无可用渠道"。
            if last_failure_response is not None:
                response = last_failure_response
                logger.warning(
                    f"V6.18: 候选被本请求失败排除集清空, 回放最后失败响应 "
                    f"({response.status_code}) 而非合成 503"
                )
                # 走下面的终态注入逻辑 (失败链 + 语义改写 + 响应头)
                return _finalize_failure_response(response, failed_channels)
            return JSONResponse(
                status_code=503,
                content={
                    "error": {
                        "message": f"No available channel for model: {model}",
                        "type": "service_unavailable",
                        "failed_channels": failed_channels,
                    }
                },
                headers={"X-AIMC-Failed-Channels": json.dumps(failed_channels, ensure_ascii=True)} if failed_channels else {},
            )

        # P0-6 (2026-08-14): 多维限额检查 (rpm/tpm/concurrent/daily/weekly/5h)
        # V4.8: 同时做 per-user 日/月 token 限额检查
        # V6.4.x (2026-09-14): 账号配额预检失败不再直接拒死请求. 旧行为是隐形
        # 429 (不 mark_failure / 不落 usage_logs / 不 failover), 生产实证:
        # deepseek_01 tpm 静态估算 (max_tokens×2 > 100000 恒真) 把 deepseek-flash
        # 兜底永久封死且看板不可见. 新行为: mark_failure 冷却该账号 (路由层跳过)
        # + 落 usage_logs + 组路由 failover 重选下一候选.
        # 用户级限额仍直接拒绝 (换渠道无济于事, 属调用方自身配额).
        if channel is not None:
            from gateway.quota import check_account_quota, check_user_quota
            from db.engine import async_session_factory
            caller_id = getattr(request.state, "caller_id", None)
            caller_key_id = getattr(request.state, "caller_key_id", None)
            async with async_session_factory() as qsession:
                # V6.6: 账号配额为纯真实测量 (usage_logs 窗口 SUM/COUNT + 内存并发),
                # 无 estimated_tokens 预留 — 旧静态门 max_tokens×2>limit 已根除
                allowed, reason = await check_account_quota(
                    qsession,
                    channel["account_id"],
                )
                if not allowed:
                    from gateway.cooldown import cooldown_manager
                    from gateway.error_classifier import ErrorCategory, ErrorInfo
                    from gateway.proxy import (
                        _extract_group_id,
                        _resolve_actual_model,
                        _write_usage_log,
                    )
                    _quota_info = ErrorInfo(
                        category=ErrorCategory.QUOTA_EXHAUSTED,
                        error_code=None,
                        error_msg=reason,
                        needs_human=True,
                        suggested_cooldown_seconds=3600,
                        suggested_probe_after_seconds=None,
                    )
                    cooldown_manager.mark_failure(
                        channel["account_id"],
                        error_info=_quota_info,
                        sibling_account_ids=route_engine.sibling_account_ids(
                            channel["id"], channel["account_id"]
                        ),
                    )
                    failed_channels.append({
                        "channel": channel["name"],
                        "account": channel.get("account_name", ""),
                        "account_id": channel.get("account_id"),
                        "status": 429,
                        "error_type": _quota_info.category.value,
                        "error_code": None,
                        "error_msg": reason[:200],
                        "needs_human": True,
                    })
                    logger.warning(
                        f"配额预检拒绝: {channel['name']}"
                        f"/{channel.get('account_name', '')} {reason}, "
                        f"quota-hop 不烧预算 (累计 {total_hops}/{_hard_hop_cap} 跳)"
                    )
                    # 失败落库 — 旧行为此路径无 usage_logs 行, 看板完全不可见
                    # 2026-12-09: 解析实际模型名 + 组名, 避免组路由配额拒绝把 model 记为 tier:xxx
                    await _write_usage_log(
                        channel["id"],
                        channel["account_id"],
                        _resolve_actual_model(channel, model),
                        input_tokens=0, output_tokens=0,
                        status_code=429,
                        latency_ms=int((time.time() - _req_start) * 1000),
                        group_id=_extract_group_id(model),
                        caller_id=caller_id,
                        caller_key_id=caller_key_id,
                        error_msg=reason[:500],
                        error_type=_quota_info.category.value,
                        needs_human=True,
                    )
                    total_hops += 1
                    if total_hops <= _hard_hop_cap:
                        continue
                    return JSONResponse(
                        status_code=429,
                        content={"error": {
                            "message": f"Quota exceeded: {reason}",
                            "type": "rate_limit_error",
                            "failed_channels": failed_channels,
                        }},
                        headers={
                            "retry-after": "60",
                            "X-AIMC-Failed-Channels": json.dumps(
                                failed_channels, ensure_ascii=False
                            ),
                            "X-AIMC-Last-Error-Type": _quota_info.category.value,
                        },
                    )

                # V4.8: per-user 日/月 token 限额 (caller_id=None 时跳过)
                if caller_id is not None:
                    u_allowed, u_reason = await check_user_quota(
                        qsession, caller_id,
                        estimated_tokens=(body_json.get("max_tokens") or 100) * 2,
                    )
                    if not u_allowed:
                        logger.warning(
                            f"用户配额拒绝: caller_id={caller_id} {u_reason}"
                        )
                        return JSONResponse(
                            status_code=429,
                            content={"error": {
                                "message": f"User quota exceeded: {u_reason}",
                                "type": "rate_limit_error",
                            }},
                            headers={"retry-after": "60"},
                        )

        # 透传请求到上游 (Phase 2.5: 传 requested_model 用于响应头 X-AIMC-Actual-Model)
        # V4.6.4/V4.6.5: 组路由优先取 _registry_model (router 注入, 仅限组路由避免共享 dict 残留污染)
        # V4.8: 传 caller_id (从 request.state, middleware 设的) 到 usage_logs
        # V4.8.1: 传 caller_key_id (api_keys.id) 到 usage_logs.key_id (多 key label 下钻)
        _is_group_req = model.startswith(("tier:", "scene:"))
        actual_model = (
            (channel.get("_registry_model") or channel.get("_actual_model"))
            if _is_group_req
            else None
        ) or model
        # 2026-12-30: 仅分组活跃成员模型放行 reasoning_effort (每跳按实际模型判定)
        _groups_fn = getattr(route_engine, "groups_containing_model", None)
        _model_in_group = bool(_groups_fn(actual_model)) if _groups_fn else False
        response = await forward_request(
            channel, body, request.headers,
            requested_model=model,
            actual_model=actual_model,
            caller_id=caller_id,
            caller_key_id=caller_key_id,
            # V6.18: 失败链 — 本跳之前已失败的跳 (逐跳累积, 终态那行带完整链)
            failed_channels=list(failed_channels) if failed_channels else None,
            model_in_group=_model_in_group,
        )

        # P1-15: 429/5xx + 还有重试机会 -> 继续下一候选
        # P2-A: 组路由 (tier:/scene:) 的上游 400 也参与 failover
        # (场景: 选了不兼容的 member 导致 400, 换下一候选可能成功;
        #  精确模型路由的 400 是客户端请求格式错误, 重试无意义, 不 failover)
        # V6.7 (2026-09-17): 流式请求同样参与 failover — proxy._forward_stream
        # 对上游 status>=400 已改为缓冲普通 Response (客户端尚未收到任何字节),
        # 旧 `not is_stream` 门使流式请求零 failover, 上游限流直接打穿到客户端
        # (生产 2026-09-17 双 429 实证, ZCode 全流量为流式)。
        is_group_route = model.startswith(("tier:", "scene:"))
        # 529: MiniMax 等非标"服务过载"码 (生产 2026-10-21 实证, tier:vision
        # 首选 m3.1-flash 撞上) — 与 503 同语义, 不 failover 会把过载打穿到客户端
        retryable_status = response.status_code in (429, 500, 502, 503, 504, 529)
        if is_group_route and response.status_code == 400:
            retryable_status = True
        if retryable_status:
            from gateway.error_classifier import classify
            # V4.9: 用 error_classifier 拿到 error_type/error_msg/needs_human
            # V6.4.x: 这里不再 mark_failure — proxy.forward_request 内部的
            # _update_cooldown 已标记过, 双重标记会把连续失败计数翻倍
            # (指数退避下首败冷却就会翻倍), 只保留分类供 failed_channels 记录
            try:
                _resp_body = response.text
            except Exception:
                _resp_body = None
            _error_info = classify(response.status_code, _resp_body, None)
            # V4.8.7 P7 + V4.9: 记录失败渠道 + 错误分类, 供最终响应注入
            failed_channels.append({
                "channel": channel["name"],
                "account": channel.get("account_name", ""),
                "account_id": channel.get("account_id"),
                "status": response.status_code,
                "error_type": _error_info.category.value,
                "error_code": _error_info.error_code,
                "error_msg": _error_info.error_msg[:200],
                "needs_human": _error_info.needs_human,
            })
            # V6.18 (2026-10-22): 把本跳失败的 (账号, 成员模型) 加入排除集,
            # 下一跳重选时不再选回同一条路。
            # 键用 _registry_model (组路由的成员 model_id) — router 侧
            # select_best_channel 正是按 member id 匹配候选, 键必须一致;
            # 精确模型路由无 _registry_model, 用实际模型名兜底。
            _failed_model = channel.get("_registry_model") or actual_model or model
            exclude_pairs.add((channel.get("account_id"), _failed_model))
            # V6.18: 留档最近一次失败响应 — 候选用尽时回放它 (保留上游真因)
            last_failure_response = response
            # V6.x quota-hop 不烧预算: 决策抽纯函数 (见 _failover_next_action)
            _action = _failover_next_action(
                _error_info.category.value, attempt, max_retries,
                total_hops, _hard_hop_cap)
            if _action == "free":
                total_hops += 1
                logger.warning(
                    f"P1-15: {channel['name']} {response.status_code} "
                    f"({_error_info.category.value}), quota-hop 不烧预算 "
                    f"(已耗 {attempt}/{max_retries}, 累计 {total_hops} 跳)"
                )
                continue
            total_hops += 1
            if _action == "budget":
                attempt += 1
                logger.warning(
                    f"P1-15: {channel['name']} {response.status_code} "
                    f"({_error_info.category.value}), "
                    f"failover 到下一候选 (attempt {attempt + 1}/{max_retries + 1})"
                )
                continue
            # "final": 预算耗尽 / quota-hop 撞硬帽 → 不 continue, 落到下方终态响应
            # (V6.18 真因回放语义不变)


        # V4.8.7 P7: 最后一次也失败 (或非 retryable), 把失败链注入响应头
        # V6.7: 只对缓冲型响应注入 — 流式成功 (StreamingResponse) 走到这里
        # 说明前面候选失败过、本次成功, 不能包成错误 JSON。
        if failed_channels and not hasattr(response, "body_iterator"):
            return _finalize_failure_response(response, failed_channels)

        return response

    # 兜底 (理论上到不了这, 但如果到说明所有重试都 continue 了)
    from fastapi.responses import JSONResponse as _JR
    return _JR(
        status_code=503,
        content={"error": {
            "message": "All upstream channels failed",
            "type": "service_unavailable",
            "failed_channels": failed_channels,
        }},
        headers={"X-AIMC-Failed-Channels": json.dumps(failed_channels, ensure_ascii=True)} if failed_channels else {},
    )
