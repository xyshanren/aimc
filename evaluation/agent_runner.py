"""Agent 边界评测 runner (POC v1, V6.23n 2026-12-06)

定位 (docs/dev/agent-eval-poc.md): T0/T1 边界裁决, 按需手动触发。
- **候选闸门**: 只对 registry active 且 tier∈{T0,T1}、且存在 **订阅/免费渠道**
  (select_channel billing_priority=["subscription","free"] 能命中) 的模型开放 —
  成本高, 不让按量付费渠道烧钱跑 agent 评测 (用户拍板 2026-12-06)。
- 执行: 每个任务 **采样 N 次** (默认 3), 每次独立调用上游一次性交付实现,
  P2 沙箱跑确定性 tests → passed/N 为该任务通过率; 结果逐行落 agent_eval_runs。
- 判定全确定性 (evaluate_solution), 不引入 llm_judge; 任务集见 agent_tasks.py。

直调上游复用 evaluation.runner 的 _call_upstream/_validate_target (不写 usage_logs,
与主评测同款 "锁单渠道直接测" 语义)。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Optional

from sqlalchemy import select

from db.engine import async_session_factory
from db.models import AgentEvalRun, ModelRegistry
from evaluation.agent_tasks import AGENT_TASK_SUITE_VERSION, AGENT_TASKS, AgentTask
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

    tasks = [t for t in AGENT_TASKS if task_ids is None or t.id in task_ids]
    rows = 0
    for task in tasks:
        passed = 0
        supply_fail = 0
        first_fail = ""
        for _ in range(samples):
            content, err = await _call_model(base_url, ch.get("api_key") or "",
                                             upstream, task)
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
                      task: AgentTask):
    """单次调用: 返回 (content, err). 瞬时故障按 eval_retry_429 退避重试.

    V6.24: 重试次数与主评测对齐 (默认 2 重试), 瞬时判定含 429/连接失败/
    超时/响应无 choices/空 content (m3.1-flash a1/a2 曾有大量无 choices, 
    kimi-k3 429 死池 — 重试再多也无救, 由 supply_failed 状态区分).
    """
    from config import settings
    from evaluation import upstream as _up

    messages = [{"role": "user", "content": task.prompt}]
    retries = int(getattr(settings, "eval_retry_429", 2))
    last_err = ""
    for attempt in range(retries + 1):
        data, err = await _up._call_upstream(
            base_url, api_key, upstream, messages, task.max_tokens,
            timeout=settings.request_timeout)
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
            await asyncio.sleep(2 ** attempt)  # 1s, 2s 退避
    return None, last_err


async def _insert(run: AgentEvalRun) -> int:
    async with async_session_factory() as session:
        session.add(run)
        await session.commit()
        return 1


async def latest_agent_runs(limit: int = 50) -> list[dict]:
    """最近 agent 评测 (按 model 聚合: 任务数/总通过/总采样/最新时间)."""
    async with async_session_factory() as session:
        rows = list((await session.execute(
            select(AgentEvalRun)
            .where(AgentEvalRun.status == "completed")
            .order_by(AgentEvalRun.id.desc())
        )).scalars().all())
        by_model: dict[str, dict] = {}
        for r in rows:
            agg = by_model.setdefault(r.model, {
                "model": r.model, "tasks": 0, "passed": 0, "samples": 0,
                "last_at": None, "suite": r.suite_version})
            agg["tasks"] += 1
            agg["passed"] += r.passed
            agg["samples"] += r.samples
            if agg["last_at"] is None or (r.created_at and r.created_at > agg["last_at"]):
                agg["last_at"] = r.created_at
        ordered = sorted(by_model.values(),
                         key=lambda d: (d["last_at"] or datetime.min), reverse=True)
        out = []
        for agg in ordered[:limit]:
            out.append({
                **{k: v for k, v in agg.items() if k != "last_at"},
                "score": round(agg["passed"] / agg["samples"], 4) if agg["samples"] else None,
                "last_at": agg["last_at"].isoformat() if agg["last_at"] else None,
            })
        return out


# re-export 供端点 import
__all__ = ["AgentEvalRun", "agent_eligible_models", "latest_agent_runs", "run_agent_eval"]