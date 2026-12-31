"""Agent 边界评测 runner (POC v1, V6.23n 2026-12-06)

定位 (docs/dev/agent-eval-poc.md): T0/T1 边界裁决, 按需手动触发。
- **候选闸门**: 只对 registry active 且 tier∈{T0,T1}、且存在 **订阅/免费渠道**
  (select_channel billing_priority=["subscription","free"] 能命中) 的模型开放 —
  成本高, 不让按量付费渠道烧钱跑 agent 评测 (用户拍板 2026-12-06)。
- 执行: 每个任务 **采样 N 次** (默认 3), 每次独立调用上游一次性交付实现,
  P2 沙箱跑确定性 tests → passed/N 为该任务通过率; 结果逐行落 agent_eval_runs。
- 判定全确定性 (evaluate_solution), 不引入 llm_judge; 任务集见 agent_tasks.py。

直调上游复用 evaluation.upstream 的 _call_upstream/_validate_target (不经网关回环);
V6.x (2026-12-31): 每次上游调用补写一行 usage_logs (group_id=EVAL_GROUP_ID="eval:agent"),
看板统计/请求日志可见评测流量; usage_feedback 排除该标记, 不污染生产用量信号。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime
from typing import Optional

from sqlalchemy import select

from db.engine import async_session_factory
from db.models import (AgentEvalRun, ModelChangeSuggestion, ModelGroupMember,
                       ModelRegistry)
from evaluation.agent_tasks import AGENT_TASK_SUITE_VERSION, AGENT_TASKS, AgentTask
from evaluation.constants import EVAL_GROUP_ID, TIER_ORDER
from evaluation.sandbox import evaluate_solution

logger = logging.getLogger(__name__)

# 成本闸门: agent 评测只允许订阅/免费渠道 (已付成本/0 元); 按量付费不开放
AGENT_BILLING_PRIORITY = ["subscription", "free"]
AGENT_TIERS = ("T0", "T1")          # 边界裁决目标档位 (注册表 curated tier)
DEFAULT_SAMPLES = 3


async def agent_eligible_models() -> list[dict]:
    """候选模型: registry active + tier∈{T0,T1} + 订阅/免费渠道可用.

    返回 [{model, tier, channel_name, upstream_model}], 按 tier/名称排序。
    """
    from gateway.router import route_engine
    await route_engine._auto_refresh_if_stale()
    regs = route_engine._registry_cache.values()
    out: list[dict] = []
    for reg in regs:
        if reg.status != "active" or reg.tier not in AGENT_TIERS:
            continue
        ch = route_engine.select_channel(
            reg.model_id, billing_priority=AGENT_BILLING_PRIORITY)
        # 成本闸门: 必须真实命中订阅/免费渠道 — select_channel 在候选全被档位
        # 过滤时会"不饿死"回落全部候选, 单看非 None 会放行按量-only 模型
        # (生产 2026-12-06 验证: 9 个 siliconflow 按量-only T1 混进候选)。
        if ch is None or ch.get("billing_mode") not in AGENT_BILLING_PRIORITY:
            continue
        out.append({
            "model": reg.model_id,
            "tier": reg.tier,
            "channel_name": ch.get("name") or "",
            "upstream_model": ch.get("_channel_model") or ch.get("_registry_model") or reg.model_id,
        })
    out.sort(key=lambda d: (d["tier"] == "T1", d["model"]))  # T0 在前
    return out


async def run_agent_eval(model: str, task_ids: Optional[list[str]] = None,
                         samples: int = DEFAULT_SAMPLES) -> int:
    """对单个模型跑一轮 agent 评测 (全部任务 × samples 次) → 落库, 返回行数.

    任务内任一次调用失败: 该采样记 pass=False (供给侧失败也如实反映 —
    agent 评测测"交付可用性", 失败即不可用); 全采样均为供给失败 → 该任务
    标 supply_failed (不是能力 0 分)。
    """
    from evaluation import upstream
    from gateway.router import route_engine

    await route_engine._auto_refresh_if_stale()
    ch = route_engine.select_channel(model, billing_priority=AGENT_BILLING_PRIORITY)
    if ch is None or ch.get("billing_mode") not in AGENT_BILLING_PRIORITY:
        # 无订阅/免费渠道 → 记一行 channel_error (前端/候选闸门已拦, 双保险)
        return await _insert(AgentEvalRun(
            model=model, task_id="(no-channel)", suite_version=AGENT_TASK_SUITE_VERSION,
            status="channel_error", samples=samples, passed=0, score=None,
            channel_error="无订阅/免费渠道 (成本闸门拦截)"))

    base_url = (ch.get("api_base") or ch.get("base_url") or "").strip()
    if not base_url or not upstream._validate_target(base_url):
        return await _insert(AgentEvalRun(
            model=model, task_id="(no-channel)", suite_version=AGENT_TASK_SUITE_VERSION,
            status="channel_error", samples=samples, passed=0, score=None,
            channel_error="渠道 base_url 无效"))
    upstream = ch.get("_channel_model") or ch.get("_registry_model") or model

    # 2026-12-18: 多模态任务 (task.images 非空) 只对模态 vision/multimodal 的模型跑;
    # 文本模型记一行 status=skipped (不调用上游, 不算失败/0 分); 无 registry 元信息时放行。
    reg = (getattr(route_engine, "_registry_cache", None) or {}).get(model)
    modality = (getattr(reg, "modality", None) or "").lower() if reg is not None else ""
    vision_ok = modality in ("", "vision", "multimodal")

    tasks = [t for t in AGENT_TASKS if task_ids is None or t.id in task_ids]
    rows = 0
    for task in tasks:
        if task.images and not vision_ok:
            rows += await _insert(AgentEvalRun(
                model=model, task_id=task.id, suite_version=AGENT_TASK_SUITE_VERSION,
                status="skipped", samples=0, passed=0, score=None,
                detail=f"模型声明模态 {modality!r}，跳过多模态任务",
                channel_name=ch.get("name") or "", upstream_model=upstream))
            logger.info("[agent_eval] %s %s skipped (modality=%s)", model, task.id, modality)
            continue
        passed = 0
        supply_fail = 0
        first_fail = ""
        for _ in range(samples):
            content, err = await _call_model(base_url, ch.get("api_key") or "",
                                             upstream, task,
                                             channel=ch, model=model)
            if err:
                supply_fail += 1
                first_fail = first_fail or f"调用失败: {err[:120]}"
                continue
            res = evaluate_solution(content, task.tests)
            if res["score"] == 1.0:
                passed += 1
            else:
                # V6.24: 取证 — 语法错误/格式失败带上输出片段, 判断是"没给代码"
                # 还是"输出截断" (glm-5.3 a1/a2 三采样全语法错误, 无片段没法查)
                snippet = " | 输出片段: " + " ".join(content.split())[:80]
                first_fail = first_fail or (res["detail"][:120] + snippet)
        # V6.24: 全采样都是供给失败 (429/空/无 choices) → supply_failed, 不是能力 0 分
        # (kimi-k3 sensenova 死池 3/3 全 429 之前显示 0%, 误导).
        status = "supply_failed" if passed == 0 and supply_fail == samples else "completed"
        rows += await _insert(AgentEvalRun(
            model=model, task_id=task.id, suite_version=AGENT_TASK_SUITE_VERSION,
            status=status, samples=samples, passed=passed,
            score=round(passed / samples, 4), detail=first_fail or "",
            channel_name=ch.get("name") or "",
            upstream_model=upstream))
        logger.info("[agent_eval] %s %s %d/%d status=%s",
                    model, task.id, passed, samples, status)
    return rows


def _is_transient(err: str) -> bool:
    """瞬时供给故障 — 重试有意义; 硬错误 (400 client_error 等) 不重试白等."""
    e = err.lower()
    return ("429" in err or "连接失败" in err or "timeout" in e or "超时" in err
            or "响应无 choices" in err or "空 content" in err)


async def _call_model(base_url: str, api_key: str, upstream: str,
                      task: AgentTask,
                      channel: Optional[dict] = None,
                      model: str = ""):
    """单次调用: 返回 (content, err). 瞬时故障按 eval_retry_429 退避重试.

    V6.24: 重试次数与主评测对齐 (默认 2 重试), 瞬时判定含 429/连接失败/
    超时/响应无 choices/空 content (m3.1-flash a1/a2 曾有大量无 choices, 
    kimi-k3 429 死池 — 重试再多也无救, 由 supply_failed 状态区分).
    V6.x (2026-12-18): 退避改为可配 eval_retry_backoff_seconds (默认 8/16/30s)
    — 共享免费池的 TPM 桶是分钟级, 旧 1s/2s 退避打完三次几乎必然全 429
    (sensenova-6.9-flash agent 评测全 supply_failed 实证).
    V6.x (2026-12-31): 传 channel 时每次上游调用补写一行 usage_logs
    (group_id=EVAL_GROUP_ID) — 评测流量进看板统计/请求日志, usage_feedback 排除。
    """
    from config import settings
    from evaluation import upstream as _up

    if task.images:
        # 多模态任务: prompt + data URI 图片以 content parts 发送 (与 OpenAI 视觉格式一致)
        parts = [{"type": "text", "text": task.prompt}]
        parts += [{"type": "image_url", "image_url": {"url": u}} for u in task.images]
        messages = [{"role": "user", "content": parts}]
    else:
        messages = [{"role": "user", "content": task.prompt}]
    retries = int(getattr(settings, "eval_retry_429", 3))
    backoff = list(getattr(settings, "eval_retry_backoff_seconds", None) or [])
    last_err = ""
    for attempt in range(retries + 1):
        t0 = time.monotonic()
        data, err = await _up._call_upstream(
            base_url, api_key, upstream, messages, task.max_tokens,
            timeout=settings.request_timeout)
        latency_ms = int((time.monotonic() - t0) * 1000)
        if channel is not None:
            await _log_eval_usage(channel, model or upstream, data, err, latency_ms)
        if err:
            last_err = err
            if not _is_transient(err):
                break  # 硬错误不重试
        else:
            content = (data or {}).get("content", "") or ""
            if content.strip():
                return content, None
            last_err = "上游返回空 content"
        if attempt < retries:
            wait = backoff[min(attempt, len(backoff) - 1)] if backoff else float(2 ** attempt)
            await asyncio.sleep(wait)  # 配置退避 (无配置时旧 1s, 2s 行为兜底)
    return None, last_err


_HTTP_STATUS_RE = re.compile(r"^HTTP (\d{3})")


async def _log_eval_usage(channel: dict, model: str, data: Optional[dict],
                          err: Optional[str], latency_ms: int) -> None:
    """V6.x (2026-12-31): agent 评测调用补写一行 usage_logs.

    评测直调上游 (不经网关回环) 原本完全不落 usage_logs → 看板统计/请求日志/成本
    核算都看不到评测流量。补一行:
    - group_id = EVAL_GROUP_ID ('eval:agent') — 看板按组聚合单列一行; usage_feedback 排除
    - 成功: token 用量 + cost_estimate / list_cost_estimate (与网关同源估算)
    - 失败: status_code 从 "HTTP xxx:" 解析 (网络/内部异常记 0) + error_classifier 分类
    写日志失败不影响评测主流程 (只 warning)。
    """
    try:
        from gateway.error_classifier import classify
        from gateway.proxy import (_estimate_cost, _estimate_list_cost,
                                   _write_usage_log)

        input_tokens = output_tokens = 0
        status_code = 200
        error_msg = error_type = error_code = None
        needs_human = None
        if err:
            m = _HTTP_STATUS_RE.match(err)
            if m:
                status_code = int(m.group(1))
                info = classify(status_code, err)
            elif err.startswith("连接失败"):
                # 网络层故障 → NETWORK_TRANSIENT (与网关同口径)
                status_code = 0
                info = classify(0, None, ConnectionError(err))
            else:
                status_code = 0
                info = classify(0, err)
            error_msg = info.error_msg
            error_type = info.category.value
            error_code = info.error_code
            needs_human = info.needs_human
        else:
            input_tokens = int((data or {}).get("prompt_tokens") or 0)
            output_tokens = int((data or {}).get("completion_tokens") or 0)
        await _write_usage_log(
            channel_id=channel.get("id"),
            account_id=channel.get("account_id"),
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            status_code=status_code,
            latency_ms=latency_ms,
            group_id=EVAL_GROUP_ID,
            cost_estimate=_estimate_cost(channel, model, input_tokens, output_tokens),
            list_cost_estimate=_estimate_list_cost(model, input_tokens, output_tokens),
            error_msg=error_msg,
            error_type=error_type,
            error_code=error_code,
            needs_human=needs_human,
        )
    except Exception as e:  # noqa: BLE001 — 日志失败绝不打断评测
        logger.warning("[agent_eval] usage_logs 写入失败 (不影响评测): %s", e)


async def _insert(run: AgentEvalRun) -> int:
    async with async_session_factory() as session:
        session.add(run)
        await session.commit()
        return 1


TASK_TITLES = {t.id: t.title for t in AGENT_TASKS}
TASK_DESCS = {t.id: t.notes for t in AGENT_TASKS}


def aggregate_latest_runs(rows: list) -> list[dict]:
    """纯函数: agent 评测「最近一轮」聚合 (rows 按 id 倒序; 每 (model, task) 取首见).

    V6.x (2026-12-18): 旧实现把全部 completed 行跨轮累加 — "任务" 列随跑轮次数
    递增 (glm-5.3 3 轮 = 9 任务)、通过率混入历史轮次, 且 supply_failed 行完全
    不显示 (全失败的模型直接消失)。现与建议规则 _latest_batch 同口径: 每个任务
    只认最新一行; 供给失败单独计数, 通过率只统计有交付的采样 (不算 0 分)。
    2026-12-18 (a4 多模态): status=skipped (文本模型跳过视觉任务) 也不计失败/0 分。
    """
    seen: set[tuple[str, str]] = set()
    by_model: dict[str, dict] = {}
    for r in rows:
        key = (r.model, r.task_id)
        if key in seen:
            continue
        seen.add(key)
        agg = by_model.setdefault(r.model, {
            "model": r.model, "tasks": 0, "tasks_ok": 0, "tasks_failed": 0,
            "tasks_skipped": 0,
            "passed": 0, "samples": 0, "last_at": None, "suite": r.suite_version,
            "task_details": [],
        })
        agg["tasks"] += 1
        if r.status == "completed":
            agg["tasks_ok"] += 1
            agg["passed"] += r.passed or 0
            agg["samples"] += r.samples or 0
        elif r.status == "skipped":
            agg["tasks_skipped"] += 1
        else:
            agg["tasks_failed"] += 1
        agg["task_details"].append({
            "task_id": r.task_id,
            "title": TASK_TITLES.get(r.task_id, ""),
            "desc": TASK_DESCS.get(r.task_id, ""),
            "status": r.status,
            "samples": r.samples or 0,
            "passed": r.passed or 0,
            "score": r.score,
            "detail": r.detail or "",
            "suite": r.suite_version,
            "at": r.created_at.isoformat() if r.created_at else None,
        })
        if agg["last_at"] is None or (r.created_at and r.created_at > agg["last_at"]):
            agg["last_at"] = r.created_at
    ordered = sorted(by_model.values(),
                     key=lambda d: (d["last_at"] or datetime.min), reverse=True)
    out = []
    for agg in ordered:
        out.append({
            **{k: v for k, v in agg.items() if k != "last_at"},
            "score": round(agg["passed"] / agg["samples"], 4) if agg["samples"] else None,
            "last_at": agg["last_at"].isoformat() if agg["last_at"] else None,
        })
    return out


async def latest_agent_runs(limit: int = 50) -> list[dict]:
    """最近一轮 agent 评测 (每任务取最新一行; 含供给失败, 带逐任务明细)."""
    async with async_session_factory() as session:
        rows = list((await session.execute(
            select(AgentEvalRun).order_by(AgentEvalRun.id.desc())
        )).scalars().all())
    return aggregate_latest_runs(rows)[:limit]


# ================= 分级/入组建议联动 (V6.25, 2026-12-06) =================
# agent 评测 → model_change_suggestions (pending, source=agent_eval), 人工在
# 建议中心审批, scripts/apply_suggestions.py 生效 (加组/tier 变更都支持)。
# 只有两条保守规则 — 降档/入组用 agent 单证据可提; **升档不做**: agent 高分
# 不代表升档 (flash 0.89 升 T0 荒谬), 升档仍需 usage+评测多证据。

AGENT_TIER_TO_GROUP = {"T0": "tier:flagship", "T1": "tier:strong"}
AGENT_DEMOTE_RATE_MAX = 0.45   # 通过率 < 此值且 ∈{T0,T1} → 建议降一档
AGENT_JOIN_RATE_MIN = 0.70     # 通过率 ≥ 此值且不在档位对应组 → 建议入组
AGENT_MIN_TASKS = 2            # 至少完成 N 个任务才给建议 (样本太少不判)
SOURCE_TAG_AGENT = "agent_eval"


async def _latest_batch() -> dict[str, dict]:
    """每模型最新一轮 (按 id 倒序首次出现的 (model,task) 集合), 只统计 completed."""
    async with async_session_factory() as session:
        rows = list((await session.execute(
            select(AgentEvalRun)
            .where(AgentEvalRun.status == "completed")
            .order_by(AgentEvalRun.id.desc())
        )).scalars().all())
    by_model: dict[str, dict] = {}
    seen: set[tuple[str, str]] = set()
    for r in rows:
        if (r.model, r.task_id) in seen:
            continue
        seen.add((r.model, r.task_id))
        agg = by_model.setdefault(r.model, {
            "model": r.model, "tasks": 0, "passed": 0, "samples": 0, "last_at": None})
        agg["tasks"] += 1
        agg["passed"] += r.passed
        agg["samples"] += r.samples
        if agg["last_at"] is None or (r.created_at and r.created_at > agg["last_at"]):
            agg["last_at"] = r.created_at
    return by_model


async def _registry_status(model: str) -> tuple[str, str]:
    """注册表 (tier, status) — 策展语义."""
    from gateway.router import route_engine
    await route_engine._auto_refresh_if_stale()
    reg = route_engine._registry_cache.get(model)
    if reg is None:
        return "", "missing"
    return getattr(reg, "tier", "") or "", getattr(reg, "status", "") or ""


async def _member_groups(model: str) -> set[str]:
    async with async_session_factory() as session:
        rows = list((await session.execute(
            select(ModelGroupMember.group_id)
            .where(ModelGroupMember.model_id == model,
                   ModelGroupMember.is_active == 1)
        )).scalars().all())
    return set(rows)


def agent_eval_suggestion_hits(agg: dict, tier: str,
                               member_groups: set[str]) -> list[dict]:
    """纯函数规则 (可单测)."""
    rate = agg["passed"] / agg["samples"] if agg["samples"] else 0.0
    hits: list[dict] = []
    if agg["tasks"] < AGENT_MIN_TASKS:
        return hits
    if tier in ("T0", "T1"):
        if rate < AGENT_DEMOTE_RATE_MAX:
            idx = TIER_ORDER.index(tier)
            lower = TIER_ORDER[min(idx + 1, len(TIER_ORDER) - 1)]
            hits.append({
                "change_type": "tier_change",
                "suggested_value": lower, "current_value": tier,
                "reason": (f"Agent 评测通过率 {rate:.0%} ({agg['passed']}/{agg['samples']}, "
                           f"{agg['tasks']} 任务) 低于降档线 {AGENT_DEMOTE_RATE_MAX:.0%} — "
                           f"长程任务交付大量失败 → 建议降档 (人工复核)"),
                "confidence": 0.5,
                "based_on": {"source": SOURCE_TAG_AGENT,
                             "rate": round(rate, 3), "passed": agg["passed"],
                             "samples": agg["samples"], "tasks": agg["tasks"]},
            })
        group = AGENT_TIER_TO_GROUP.get(tier)
        if rate >= AGENT_JOIN_RATE_MIN and group and group not in member_groups:
            hits.append({
                "change_type": "add_to_group",
                "suggested_value": group, "current_value": None,
                "reason": (f"Agent 评测通过率 {rate:.0%} 支撑 {tier} 档, 但不在 {group} — "
                           f"建议入组 (人工复核后由建议中心应用)"),
                "confidence": 0.55,
                "based_on": {"source": SOURCE_TAG_AGENT, "rate": round(rate, 3),
                             "tier": tier, "group": group},
            })
    return hits


async def generate_agent_suggestions(apply: bool = False) -> int:
    """汇总 agent 评测最新一轮 → 写 pending 建议 (去重). 返回写入条数."""
    aggs = await _latest_batch()
    created = 0
    async with async_session_factory() as session:
        pending = set((m, t, v or "") for m, t, v in list((await session.execute(
            select(ModelChangeSuggestion.model_id, ModelChangeSuggestion.change_type,
                   ModelChangeSuggestion.suggested_value)
            .where(ModelChangeSuggestion.status == "pending")
        )).all()))
        for model, agg in sorted(aggs.items()):
            tier, status = await _registry_status(model)
            if status != "active":
                continue  # 非 active 不参与建议 (幽灵/退役)
            groups = await _member_groups(model)
            for h in agent_eval_suggestion_hits(agg, tier, groups):
                key = (model, h["change_type"], h["suggested_value"] or "")
                if key in pending:
                    continue
                session.add(ModelChangeSuggestion(
                    model_id=model, change_type=h["change_type"],
                    suggested_value=h["suggested_value"],
                    current_value=h["current_value"],
                    reason=h["reason"], confidence=h["confidence"],
                    based_on=json.dumps(h["based_on"], ensure_ascii=False),
                    status="pending", created_at=datetime.now()))
                pending.add(key)
                created += 1
        if created:
            await session.commit()
    return created


# re-export 供端点 import
__all__ = ["AgentEvalRun", "agent_eligible_models", "aggregate_latest_runs",
           "latest_agent_runs", "run_agent_eval", "generate_agent_suggestions",
           "agent_eval_suggestion_hits", "SOURCE_TAG_AGENT"]