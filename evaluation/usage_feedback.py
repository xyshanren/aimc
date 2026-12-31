"""P3 使用数据回流修正 — 用量画像 → 组/tier 调整建议 (写入既有建议中心)

定位 (用户原话: "后面使用一段时间后再根据使用情况修正（结合已有模块）"):
- 已有方案 A 建议机制 (intelligence/analytics/suggest_changes.py) 是 model_cards
  分数驱动; 本模块补上 **纯用量证据** 维度的修正 — 两者共用 model_change_suggestions
  表与看板「建议中心」审批 + scripts/apply_suggestions.py 应用, 不新起一套流程。
- 只产生 **pending 建议**, 人工审批后才生效 (与方案 A 一致的 "建议 ≠ 执行")。

规则 (阈值集中在本文件顶部, 看板 API 与 CLI 共用):
1. tier_change 降档:   窗口内成功率 < 0.85 且样本 >= 20 → 建议降一档 (T0→T1 依此类推)
2. tier_change 升档:   窗口内成功率 >= 0.98 且样本 >= 50, 且 P1 评测 (model_eval_runs
                        最新一轮) 定级高于当前 registry.tier → 建议升到评测定级
                       (usage 证明"扛得住", 评测证明"配得上", 双证据才升)
3. add_to_group:       usage_logs.group_id 指向某组但模型不是该组成员 (fallback/透传
                       实际在扛流量), 组内样本 >= 20 且成功率 >= 0.9 → 建议加入该组
4. remove_from_group:  组成员 30 天零用量 (成员加入 > 7 天, 防误伤刚入组的新模型)
                       → 建议移出该组

运行方式:
    python -m evaluation.usage_feedback [--apply] [--window-days 14]
默认 dry-run 只打印; --apply 才写 model_change_suggestions (调度器每周一 09:00 带 --apply)。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from statistics import median
from typing import Optional

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from db.engine import async_session_factory
from db.models import (
    ModelChangeSuggestion, ModelEvalRun, ModelGroup, ModelGroupMember, ModelRegistry,
    RequestTranscript, UsageLog,
)
from evaluation.constants import EVAL_GROUP_ID  # 评测流量标记 (collect_usage 排除)
from evaluation.constants import TIER_ORDER  # 能力档序单一事实源 (P2 入组校验共用)

logger = logging.getLogger(__name__)

# ---------------- 阈值 (集中于此, 后续看板/api 可调) ----------------
WINDOW_DAYS = 14              # 用量证据窗口
DEMOTE_SUCCESS_MAX = 0.85     # 低于此成功率且样本充足 → 降档
MIN_N_DEMOTE = 20
PROMOTE_SUCCESS_MIN = 0.98    # 高于此成功率且样本充足 → 具备升档的用量条件
MIN_N_PROMOTE = 50
ADDTOGROUP_SUCCESS_MIN = 0.9
MIN_N_ADDTOGROUP = 20
DEAD_DAYS = 30                # 零用量天数 → 移出组成员
MIN_MEMBER_AGE_DAYS = 7       # 成员加入不足此天数不判"死成员" (防误伤刚入组)
MAX_SUGGESTIONS_PER_MODEL = 2

SOURCE_TAG = "usage_feedback"  # based_on JSON 里标记来源, 看板/查询据此区分

# 供给侧失败 = 供给/额度/网络问题, 修好即恢复, **不能当能力证据降档**
# (2026-12-04 生产 dry-run 实证: glm-5.3 79%、kimi-k3 3% 成功率, 失败几乎全是
#  rate_limited / quota_exhausted — 是周配额与免费池死循环, 不是模型变笨)
SUPPLY_ERROR_TYPES = frozenset({
    "quota_exhausted", "auth_failed", "rate_limited", "network_transient",
    "context_window",   # 客户端侧超窗, 行为中性
})
QUALITY_DOMINANCE = 0.5        # 非供给失败占比 ≥ 此值才算能力/可用性证据
MIN_QUALITY_FAILURES = 5       # 且非供给失败数 ≥ 此值 (小样本不判)


def next_lower_tier(tier: str) -> Optional[str]:
    if tier not in TIER_ORDER or tier == TIER_ORDER[-1]:
        return None
    return TIER_ORDER[TIER_ORDER.index(tier) + 1]


# ---------------- 画像 ----------------

@dataclass
class UsageStats:
    model: str
    total: int = 0
    ok: int = 0
    error_types: Counter = field(default_factory=Counter)
    group_count: Counter = field(default_factory=Counter)   # group_id -> 请求数
    group_ok: Counter = field(default_factory=Counter)      # group_id -> 成功数
    latency_ms: list[int] = field(default_factory=list)
    input_tokens: list[int] = field(default_factory=list)
    output_tokens: list[int] = field(default_factory=list)

    @property
    def success_rate(self) -> float:
        return self.ok / self.total if self.total else 0.0

    def p95_latency_ms(self) -> Optional[int]:
        if not self.latency_ms:
            return None
        xs = sorted(self.latency_ms)
        return xs[min(len(xs) - 1, int(len(xs) * 0.95))]

    def avg_latency_ms(self) -> Optional[int]:
        return int(median(self.latency_ms)) if self.latency_ms else None

    def avg_input_tokens(self) -> Optional[int]:
        return int(sum(self.input_tokens) / len(self.input_tokens)) if self.input_tokens else None

    def avg_output_tokens(self) -> Optional[int]:
        return int(sum(self.output_tokens) / len(self.output_tokens)) if self.output_tokens else None

    def long_ctx_share(self, threshold: int = 128000) -> float:
        """input ≥ threshold 的请求占比 — 真实"深上下文托付"证据 (V6.23k)."""
        return (sum(1 for t in self.input_tokens if t >= threshold) / len(self.input_tokens)
                if self.input_tokens else 0.0)


async def collect_usage(session: AsyncSession, window_days: int = WINDOW_DAYS) -> dict[str, UsageStats]:
    """窗口内 usage_logs → 按 model 聚合 (SQL 只取行, Python 聚合, 行数可控).

    V6.x (2026-12-31): 排除 group_id=EVAL_GROUP_ID 的 agent 评测流量 — 评测调用现在
    也写 usage_logs (看板可见), 但评测流量不代表生产使用, 不能进"30d 零用量/成功率"
    等建议信号。
    """
    cutoff = datetime.now() - timedelta(days=window_days)
    rows = list((await session.execute(
        select(UsageLog.model, UsageLog.group_id, UsageLog.status_code,
               UsageLog.error_type, UsageLog.latency_ms,
               UsageLog.input_tokens, UsageLog.output_tokens)
        .where(UsageLog.created_at >= cutoff)
        .where(or_(UsageLog.group_id.is_(None),
                   UsageLog.group_id != EVAL_GROUP_ID))
    )).all())
    stats: dict[str, UsageStats] = {}
    for model, gid, status, err_type, lat, in_tok, out_tok in rows:
        if not model:
            continue
        s = stats.setdefault(model, UsageStats(model=model))
        s.total += 1
        if status is not None and 200 <= status < 300:
            s.ok += 1
        if err_type:
            s.error_types[err_type] += 1
        if gid:
            s.group_count[gid] += 1
            if status is not None and 200 <= status < 300:
                s.group_ok[gid] += 1
        if lat:
            s.latency_ms.append(lat)
        if in_tok:
            s.input_tokens.append(in_tok)
        if out_tok:
            s.output_tokens.append(out_tok)
    return stats


# ---------------- transcript 行为信号 (V6.23k, P3 第 1 步产物) ----------------

@dataclass
class TranscriptSignals:
    """单模型 agent 行为信号 — 从 message_skeleton 汇总 token 数, 不解析被截断 body."""
    samples: int = 0                 # transcript 行数
    depth: list[int] = field(default_factory=list)   # 每请求携带的用户轮数
    tool_rounds: int = 0             # 含工具调用的请求数
    tool_fail: int = 0               # 工具回合且 status>=400

    @property
    def depth_median(self) -> Optional[int]:
        return int(median(self.depth)) if self.depth else None

    @property
    def tool_fail_rate(self) -> Optional[float]:
        return self.tool_fail / self.tool_rounds if self.tool_rounds else None


async def collect_transcript_signals(session: AsyncSession,
                                     window_days: int = WINDOW_DAYS) -> dict[str, TranscriptSignals]:
    """transcripts (72h 保留, window 内) → 按 skeleton `m~<解析后模型>` 聚合.

    V6.23k: 骨架全状态写 + 首 token 汇总 `s~u=<轮数>,tc=<调用>,tr=<结果>` —
    深度/工具信号直接数 token, 不受 request_body 50000 截断影响 (生产实测
    直接解析 body 96% 失败)。组路由时 transcript.model 列是 tier:xxx, 必须
    用 m~ 里的解析后模型聚合; 无 m~ 的旧行 (V6.23k 前) 按 a~tc token 兜底记
    工具回合, 丢组名行。
    """
    import re
    cutoff = datetime.now() - timedelta(days=window_days)
    rows = list((await session.execute(
        select(RequestTranscript.model, RequestTranscript.message_skeleton,
               RequestTranscript.status_code)
        .where(RequestTranscript.created_at >= cutoff)
    )).all())
    out: dict[str, TranscriptSignals] = {}
    for _model_col, skeleton, status in rows:
        sk = skeleton or ""
        m = re.search(r"(?:^|\|)m~([^|]+)", sk)
        key = m.group(1) if m else _model_col
        if not key or key.startswith(("tier:", "scene:")):
            continue  # 无 m~ 的旧组名行无法归模型, 丢
        agg = out.setdefault(key, TranscriptSignals())
        agg.samples += 1
        summ = re.search(r"(?:^|\|)s~u=(\d+),tc=(\d+),tr=(\d+)", sk)
        if summ:
            agg.depth.append(int(summ.group(1)))
            has_tool = int(summ.group(2)) > 0 or int(summ.group(3)) > 0
        else:
            has_tool = "a~tc" in sk  # 旧行 (只有失败请求有骨架) 兜底
        if has_tool:
            agg.tool_rounds += 1
            if status is not None and status >= 400:
                agg.tool_fail += 1
    return out


# ---------------- 规则 (纯函数, 可单测) ----------------

@dataclass
class RuleHit:
    model: str
    change_type: str
    suggested_value: str
    current_value: Optional[str]
    reason: str
    confidence: float
    based_on: dict


@dataclass
class MembershipCtx:
    """规则判定所需的外部事实: 组成员/tier/成员加入时间/最新评测定级."""
    member_of: dict[str, set[str]]      # model -> {group_id}
    member_since: dict[tuple, datetime]  # (model, group) -> created_at
    registry_tier: dict[str, str]       # model -> tier
    eval_tier: dict[str, str]           # model -> 最新评测建议 tier (无评测则缺)


def apply_rules(stats: dict[str, UsageStats], ctx: MembershipCtx,
                window_days: int = WINDOW_DAYS,
                alive_models: Optional[set[str]] = None,
                notes_out: Optional[list[str]] = None,
                signals: Optional[dict[str, TranscriptSignals]] = None) -> list[RuleHit]:
    """规则判定.

    Args:
        stats: 窗口内 (window_days) 用量画像 — 规则 1-3 用
        alive_models: DEAD_DAYS 内有任何用量的模型集合 — 规则 4 用
                      (零用量的模型不会出现在 stats 里, 必须单独判定)
        notes_out: 传入列表时, 把"判定为供给侧问题故跳过降档"等说明追加进去
                   (CLI/日志可见, 避免"为什么没建议"变成黑盒)
        signals: V6.23k transcript 行为信号 {model: TranscriptSignals} —
                 升档时作为"真实长程托付"佐证写入 reason/based_on。
    """
    hits: list[RuleHit] = []
    alive = alive_models if alive_models is not None else set(stats)

    for model, s in sorted(stats.items()):
        tier = ctx.registry_tier.get(model)

        # 规则 1: 降档 — 仅当失败以"非供给侧"为主 (能力/可用性证据) 才降;
        #         供给侧失败 (429/配额/key) 主导时跳过, 因为修好供给即恢复。
        if (tier and s.total >= MIN_N_DEMOTE and s.success_rate < DEMOTE_SUCCESS_MAX
                and next_lower_tier(tier) is not None):
            labeled = sum(s.error_types.values())
            supply = sum(c for t, c in s.error_types.items() if t in SUPPLY_ERROR_TYPES)
            quality = labeled - supply
            errs = ", ".join(f"{k}×{v}" for k, v in s.error_types.most_common(3)) or "未知"
            if (labeled and quality / labeled >= QUALITY_DOMINANCE
                    and quality >= MIN_QUALITY_FAILURES):
                hits.append(RuleHit(
                    model=model, change_type="tier_change",
                    suggested_value=next_lower_tier(tier), current_value=tier,
                    reason=(f"{window_days}d 成功率 {s.success_rate:.0%} (n={s.total}, "
                            f"失败 {s.total - s.ok} 次: {errs}), 非供给侧失败占 "
                            f"{quality}/{labeled} → 降一档"),
                    confidence=0.6,
                    based_on={"source": SOURCE_TAG, "window_days": window_days,
                              "total": s.total, "ok": s.ok,
                              "success_rate": round(s.success_rate, 3),
                              "quality_failures": quality, "supply_failures": supply}))
            else:
                note = (f"{model}: 成功率 {s.success_rate:.0%} (n={s.total}, {errs}) "
                        f"但失败以供给侧为主 (供给 {supply}/{labeled}) → 跳过降档, 先查供给")
                logger.info("P3 跳过降档 — %s", note)
                if notes_out is not None:
                    notes_out.append(note)

        # 规则 2: 升档 (usage 强 + P1 评测支持, 双证据)
        eval_t = ctx.eval_tier.get(model)
        if (tier and eval_t and eval_t != tier
                and TIER_ORDER.index(eval_t) < TIER_ORDER.index(tier)
                and s.total >= MIN_N_PROMOTE and s.success_rate >= PROMOTE_SUCCESS_MIN):
            # V6.23k: transcript 行为信号做升档佐证 — "真实长程托付" 证据
            # (深上下文占比/agent 轮数/工具失败率), 只在有样本时附.
            sig = (signals or {}).get(model)
            sig_based: dict = {}
            sig_text = ""
            if sig and sig.depth_median is not None:
                sig_based = {
                    "long_ctx_share": round(s.long_ctx_share(), 3),
                    "depth_median": sig.depth_median,
                    "tool_fail_rate": (round(sig.tool_fail_rate, 3)
                                       if sig.tool_fail_rate is not None else None),
                    "transcript_samples": sig.samples,
                }
                sig_text = (f"; 行为信号 (transcript n={sig.samples}): 深上下文占比 "
                            f"{s.long_ctx_share():.0%}、agent 轮数中位 {sig.depth_median}"
                            + (f"、工具失败率 {sig.tool_fail_rate:.0%}"
                               if sig.tool_fail_rate is not None else ""))
            hits.append(RuleHit(
                model=model, change_type="tier_change",
                suggested_value=eval_t, current_value=tier,
                reason=(f"{window_days}d 成功率 {s.success_rate:.1%} (n={s.total}) 稳定扛流量, "
                        f"且 P1 评测定级 {eval_t} 高于当前 {tier} → 升到评测定级"
                        + sig_text),
                confidence=0.7, based_on={"source": SOURCE_TAG, "window_days": window_days,
                                          "total": s.total, "success_rate": round(s.success_rate, 3),
                                          "eval_tier": eval_t, **sig_based}))

        # 规则 3: 加入组 (fallback 实际在扛流量的组)
        for gid, cnt in s.group_count.items():
            members = ctx.member_of.get(model, set())
            if gid in members:
                continue
            ok = s.group_ok.get(gid, 0)
            if cnt >= MIN_N_ADDTOGROUP and ok / cnt >= ADDTOGROUP_SUCCESS_MIN:
                hits.append(RuleHit(
                    model=model, change_type="add_to_group",
                    suggested_value=gid, current_value=None,
                    reason=(f"{window_days}d 在 {gid} 的请求 {cnt} 次 (成功率 {ok / cnt:.0%}), "
                            f"但非该组成员 — 疑似 fallback/透传在扛流量 → 建议入组"),
                    confidence=0.55,
                    based_on={"source": SOURCE_TAG, "window_days": window_days,
                              "group_id": gid, "total": cnt, "ok": ok,
                              "success_rate": round(ok / cnt, 3)}))
            elif cnt >= MIN_N_ADDTOGROUP:
                # 有量但成功率不达标 → 不建议入组 (必被拒), 只留痕供排查
                # (生产实证: kimi-k3 已软删出 flagship, 仍有 149 次 fallback 落进去, 3% 成功)
                note = (f"{model}: 在 {gid} 有 {cnt} 次 fallback 请求但成功率仅 "
                        f"{ok / cnt:.0%} → 不建议入组, 先查供给/质量 (白烧 failover 预算)")
                logger.info("P3 fallback 留痕 — %s", note)
                if notes_out is not None:
                    notes_out.append(note)

        # 规则 4: 移出组 (DEAD_DAYS 零用量; 入组未满 7 天的跳过)
    # 注意: 零用量的模型根本不在 stats 里, 必须遍历全部活跃成员判定。
    for model, groups in sorted(ctx.member_of.items()):
        if model in alive:
            continue
        for gid in sorted(groups):
            since = ctx.member_since.get((model, gid))
            if since and datetime.now() - since < timedelta(days=MIN_MEMBER_AGE_DAYS):
                continue
            # suggested_value 必须带组名 (与 suggest_changes / model_absence 同形):
            # 应用器按它找目标组 — 留空的旧行曾 SKIP 却被标 applied (2026-12-09 修)
            hits.append(RuleHit(
                model=model, change_type="remove_from_group",
                suggested_value=gid, current_value=gid,
                reason=f"{DEAD_DAYS}d 无任何用量, 仍是 {gid} 活跃成员 → 建议移出",
                confidence=0.5,
                based_on={"source": SOURCE_TAG, "group_id": gid, "dead_days": DEAD_DAYS}))

    # 单模型建议数上限 (按置信度取前 N) — 防一个模型刷屏建议中心
    capped: list[RuleHit] = []
    by_model: dict[str, list[RuleHit]] = {}
    for h in hits:
        by_model.setdefault(h.model, []).append(h)
    for model, hs in by_model.items():
        capped.extend(sorted(hs, key=lambda x: -x.confidence)[:MAX_SUGGESTIONS_PER_MODEL])
    return capped


# ---------------- 落库 (去重 + 只写 pending) ----------------

async def _existing_pending(session: AsyncSession) -> set[tuple[str, str, str]]:
    rows = list((await session.execute(
        select(ModelChangeSuggestion.model_id, ModelChangeSuggestion.change_type,
               ModelChangeSuggestion.suggested_value)
        .where(ModelChangeSuggestion.status == "pending")
    )).all())
    return {(m, t, v or "") for m, t, v in rows}


async def write_suggestions(session: AsyncSession, hits: list[RuleHit]) -> int:
    existing = await _existing_pending(session)
    created = 0
    for h in hits:
        key = (h.model, h.change_type, h.suggested_value)
        if key in existing:
            logger.info("跳过重复 pending 建议: %s %s -> %s", h.model, h.change_type, h.suggested_value)
            continue
        session.add(ModelChangeSuggestion(
            model_id=h.model, change_type=h.change_type,
            suggested_value=h.suggested_value, current_value=h.current_value,
            reason=h.reason, confidence=round(h.confidence, 3),
            based_on=json.dumps(h.based_on, ensure_ascii=False),
            status="pending", created_at=datetime.now(),
        ))
        existing.add(key)
        created += 1
    await session.commit()
    return created


# ---------------- 编排 ----------------

async def generate_suggestions(apply: bool = False,
                               window_days: int = WINDOW_DAYS,
                               notes_out: Optional[list[str]] = None) -> list[RuleHit]:
    """主入口: 采集画像 → 规则 → (可写) 落库. 返回命中的建议 (写库前后都一样)."""
    async with async_session_factory() as session:
        stats = await collect_usage(session, window_days=window_days)
        # V6.23k: transcript 行为信号 (72h 保留, 升档佐证)
        signals = await collect_transcript_signals(session, window_days=window_days)
        # 规则 4 单独要 30 天存活集合 (零用量模型不在 stats 里)
        alive = set(await collect_usage(session, window_days=DEAD_DAYS))
        ctx = await _build_ctx(session)
        hits = apply_rules(stats, ctx, window_days=window_days, alive_models=alive,
                           notes_out=notes_out, signals=signals)
        if apply and hits:
            await write_suggestions(session, hits)
        return hits


async def _build_ctx(session: AsyncSession) -> MembershipCtx:
    member_of: dict[str, set[str]] = {}
    member_since: dict[tuple, datetime] = {}
    rows = list((await session.execute(
        select(ModelGroupMember.model_id, ModelGroupMember.group_id,
               ModelGroupMember.created_at)
        .where(ModelGroupMember.is_active == 1)
    )).all())
    for model, gid, since in rows:
        member_of.setdefault(model, set()).add(gid)
        member_since[(model, gid)] = since

    tiers = {r.model_id: r.tier for r in (await session.execute(
        select(ModelRegistry.model_id, ModelRegistry.tier)
        .where(ModelRegistry.status == "active")
    )).all()}

    eval_tiers: dict[str, str] = {}
    # 评测表缺失时 (如 CLI 在 init_db 之前跑 / 全新库) 不该让整个 P3 硬失败:
    # 降档/入组/移出三条规则不依赖评测定级, 照常产出; 升档规则静默失效并留 WARNING。
    try:
        evals = list((await session.execute(
            select(ModelEvalRun.model, ModelEvalRun.tier)
            .where(ModelEvalRun.status == "completed")
            .order_by(ModelEvalRun.id.desc())
        )).all())
        for model, tier in evals:
            if model not in eval_tiers:  # 首个 (最新) 生效
                eval_tiers[model] = tier
    except Exception as e:  # noqa: BLE001 — 缺表/迁移中场景, 明确降级而非吞掉
        logger.warning("读取评测表失败, 升档规则本次不参与判定: %s", e)

    return MembershipCtx(member_of=member_of, member_since=member_since,
                         registry_tier=tiers, eval_tier=eval_tiers)


def _fmt(hits: list[RuleHit], notes: Optional[list[str]] = None) -> None:
    if notes:
        for n in notes:
            print("跳过: %s" % n)
    if not hits:
        print("无使用数据回流建议 (规则未命中).")
        return
    for h in hits:
        print("%-16s %-18s %-12s -> %-12s conf=%.2f | %s"
              % (h.model, h.change_type, h.current_value or "-",
                 h.suggested_value or "-", h.confidence, h.reason))


def main() -> None:
    parser = argparse.ArgumentParser(description="P3: 使用数据回流修正建议生成器")
    parser.add_argument("--apply", action="store_true", help="写 model_change_suggestions (默认 dry-run)")
    parser.add_argument("--window-days", type=int, default=WINDOW_DAYS)
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    notes: list[str] = []
    hits = asyncio.run(generate_suggestions(apply=args.apply,
                                            window_days=args.window_days,
                                            notes_out=notes))
    _fmt(hits, notes)
    if args.apply:
        print("--apply: 已写入 pending 建议, 看板「建议中心」人工审批后生效.")


if __name__ == "__main__":
    main()