"""计分与定级 — 维度分 → 总分 → 定级建议

语义对齐 registry 的 tier 体系 (T0/T1/T2/T3), 与组语义准入单一事实源
(组里怎么用, 评测就怎么建议 — 见 [[group-admission-rules-single-source]]):

    T0 → tier:flagship    (旗舰, 全维均衡优秀)
    T1 → tier:strong      (强, 主要维度优秀但略有短板)
    T2 → tier:balanced    (均衡, 够用)
    T3 → tier:light       (轻载, 或明显短板)

阈值是粗筛用的起点值, 全部集中在这一处便于后续按实测调 —
P1 不追求一次调准, P3 会用 usage 数据回流修正。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Optional

from evaluation.question_bank import DIMENSIONS, DIMENSION_BY_KEY, Question


@dataclass
class QuestionResult:
    question: Question
    score: float
    detail: str
    latency_ms: Optional[int] = None
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    skipped: bool = False
    errored: bool = False


def dimension_scores(results: Iterable[QuestionResult]) -> dict[str, float]:
    """维度分 = 组内题目按题权重加权 (仅统计已作答题目)."""
    acc: dict[str, list[tuple[float, float]]] = {}
    for r in results:
        if r.skipped:
            continue
        # V6.23e: errored (调用失败/429/空 content/裁判全不可用) 不计入维度平均 —
        # 供给侧故障不是模型能力证据 (与 P3 "429/配额不能当能力降档证据" 同源)。
        # 错误数仍由 run.errors 上报, 不隐藏。生产实证: 裁判故障 14/144 题假 0 分
        # 把 m4 code 维压到 0.64 (真实 ~0.9), 误判 m3.1-flash > m4。
        if r.errored:
            continue
        acc.setdefault(r.question.dimension, []).append((r.score, r.question.weight))
    out: dict[str, float] = {}
    for dim, items in acc.items():
        w_sum = sum(w for _, w in items)
        out[dim] = sum(s * w for s, w in items) / w_sum if w_sum > 0 else 0.0
    return out


def total_score(dim_scores: dict[str, float],
                covered_dims: Optional[Iterable[str]] = None) -> Optional[float]:
    """总分 = 参与维度按 DIMENSIONS 权重加权并归一.

    只作答了一个维度也照常出总分 (归一), 由建议备注说明"证据不足"。
    一个维度都没作答 → None (无分可算)。
    """
    dims = list(covered_dims or dim_scores.keys())
    pairs = [(DIMENSION_BY_KEY[d].weight, dim_scores[d]) for d in dims
             if d in dim_scores and d in DIMENSION_BY_KEY]
    if not pairs:
        return None
    w_sum = sum(w for w, _ in pairs)
    if w_sum <= 0:
        return None
    return round(sum(w * s for w, s in pairs) / w_sum, 4)


def effective_score(results: Iterable[QuestionResult]) -> Optional[float]:
    """实得分 (V6.23m): **errored 题按 0 计**, skipped 排除 — 渠道供给不稳定
    也照实扣分, 横向比较才公平 (能力分排除失败题, 实得分把失败算进去)。

    与 total_score 同构 (题权重 → 维度权重归一), 唯一差异: errored 不再跳过,
    而是以 0 分计入维度分母。某维度全部 errored → 该维 0 分 (仍参与加权)。

    应用: 评测页展示 "能力分 X · 实得 Y" — qwen3.5-4b 案例 = 能力 0.9647
    (7 题供给失败被排除) vs 实得 ~0.70 (7 题按 0 计)。定级仍用能力分 +
    错误率惩罚双轨 (能力语义), 实得分负责"诚实视图"。
    """
    dims: dict[str, list[tuple[float, float]]] = {}
    for r in results:
        if r.skipped:
            continue
        dims.setdefault(r.question.dimension, []).append(
            (0.0 if r.errored else r.score, r.question.weight))
    pairs: list[tuple[float, float]] = []
    for dim, items in dims.items():
        w_sum = sum(w for _, w in items)
        if w_sum <= 0:
            continue
        pairs.append((DIMENSION_BY_KEY[dim].weight,
                      sum(s * w for s, w in items) / w_sum))
    w_sum = sum(w for w, _ in pairs)
    if not pairs or w_sum <= 0:
        return None
    return round(sum(w * s for w, s in pairs) / w_sum, 4)


def coverage(results: Iterable[QuestionResult]) -> Optional[float]:
    """覆盖率 = 适用(未跳过)题 / 总题数 — 展示"证据面"多大.

    text 模型多模态题跳过 → 覆盖率 <1 不是缺陷; 但同为高分时, 覆盖率低的
    模型实际证据更少 (qwen3.5-4b: text 模态, 27/33=0.82)。
    """
    rows = list(results)
    if not rows:
        return None
    skipped = sum(1 for r in rows if r.skipped)
    return round((len(rows) - skipped) / len(rows), 3)


# 定级阈值 (起始值, 待 P3 数据回流微调)
# V6.23g (2026-12-05): T0 0.85→0.92 — 实证 qwen3-8b (8B 小模型) 在旧阈值下拿
# 0.9228 得 T0 (题库加难度梯度后仍如此), 与"旗舰 T0"语义不符。0.92 让满分/
# 近满分才进 T0, 小模型落 T1。阈值是粗筛起点, A 方案难度校准后可能再调。
TIER_THRESHOLDS: tuple[tuple[float, str], ...] = (
    (0.92, "T0"),
    (0.70, "T1"),
    (0.50, "T2"),
)

# V6.23g: errored 比例惩罚阈值 (errored = 调用失败/空 content/裁判全不可用,
# 属供给侧故障非模型能力, 但错误率过高说明该轮评测证据不足)
ERROR_RATE_DOWNGRADE = 0.10   # ≥10% errored → confidence 降一档
# V6.23m (2026-12-06): 0.25 → 0.20 — 生产实证 qwen3.5-4b 21% errored (7/33 题
# siliconflow 连接失败) 排除了失败题后 renorm 抬到 T0 建议, 21% 刚好卡在旧阈值
# 25% 下面。错误率 ≥20% 说明本轮证据已明显残缺, tier 强制降一档。
ERROR_RATE_UNRELIABLE = 0.20  # ≥20% errored → 标记不可信, tier 强制降一档

# 能力档序 (单一事实源: P2 入组校验与 P3 升降档规则都从这里取)
TIER_ORDER = ["T0", "T1", "T2", "T3"]

TIER_TO_GROUP = {"T0": "tier:flagship", "T1": "tier:strong",
                 "T2": "tier:balanced", "T3": "tier:light"}


@dataclass
class TierSuggestion:
    tier: str
    group: str
    confidence: str          # high / medium / low
    notes: list[str]


def suggest_tier(total: Optional[float], dim_scores: dict[str, float],
                 model_modality: Optional[str] = None,
                 error_rate: Optional[float] = None) -> TierSuggestion:
    """由总分 + 维度覆盖情况给出定级建议.

    confidence 规则 (证据不足就降档建议, 不硬给高置信):
    - 维度全作答 (5/5) → high; 缺 1 个 → medium; 缺 ≥2 → low
    - 多模态题被跳过 (模型是纯文本) → 已算缺 1 维
    - V6.23g: errored 比例 ≥10% → confidence 再降一档; ≥25% → tier 强制降一档
      (实证 qwen3-8b 4/22=18% errored 却拿 medium confidence + T0, 证据不足)
    """
    notes: list[str] = []
    if total is None:
        return TierSuggestion("T3", TIER_TO_GROUP["T3"], "low",
                              ["无有效作答, 无法定级", "检查上游连通性与模型可用性"])

    tier = "T3"
    for threshold, t in TIER_THRESHOLDS:
        if total >= threshold:
            tier = t
            break

    missing = [d.key for d in DIMENSIONS if d.key not in dim_scores]
    if model_modality and model_modality != "multimodal" and missing:
        notes.append(f"模型声明模态 {model_modality!r}, 多模态题已跳过/未评测")
    if missing:
        notes.append("未覆盖维度: " + ", ".join(missing))

    skip_count = len(missing)
    confidence = "high" if skip_count <= 0 else ("medium" if skip_count == 1 else "low")
    if confidence != "high":
        notes.append(f"证据不足 (缺 {skip_count} 维), 建议置信 {confidence} — 补测后确认")

    # V6.23g: errored 比例惩罚 (供给侧故障 ≠ 能力, 但错误率高说明本轮证据不足)
    if error_rate is not None and error_rate > 0:
        if error_rate >= ERROR_RATE_UNRELIABLE:
            # 强制降一档 (T0→T1 / T1→T2 / T2→T3 / T3 保持)
            idx = TIER_ORDER.index(tier)
            tier = TIER_ORDER[min(idx + 1, len(TIER_ORDER) - 1)]
            confidence = "low"
            notes.append(
                f"错误率 {error_rate:.0%} ≥ {ERROR_RATE_UNRELIABLE:.0%} (评测不可信), "
                f"tier 强制降一档 → {tier}, 建议重测"
            )
        elif error_rate >= ERROR_RATE_DOWNGRADE:
            confidence = "low" if confidence == "medium" else (
                "medium" if confidence == "high" else "low")
            notes.append(
                f"错误率 {error_rate:.0%} ≥ {ERROR_RATE_DOWNGRADE:.0%}, "
                f"置信降档 → {confidence} (建议重测确认)"
            )

    return TierSuggestion(tier, TIER_TO_GROUP[tier], confidence, notes)


def score_band(total: Optional[float]) -> str:
    """看板用的可读档位."""
    if total is None:
        return "—"
    for threshold, t in TIER_THRESHOLDS:
        if total >= threshold:
            return t
    return "T3"