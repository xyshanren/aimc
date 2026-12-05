"""题库难度校准 (V6.23g, 方案 A) — 从已有评测结果算每题区分度。

背景 (2026-12-05): 题库加难度梯度后实测四档模型 (m4 / glm-5.4 / m3.1-flash /
qwen3-8b), 新增 5 题几乎全对 — 贝叶斯陷阱 4/4、LRU 3/3、干扰针 4/4、网格题 3/3。
"难题"在现代模型面前不难 (训练数据高频内容), 题库失去区分度, 定级建议失真
(qwen3-8b 得 T0)。

本脚本不重跑评测 (省成本), 从 model_eval_runs / model_eval_question_results
读已有数据, 输出:
1. 每题在各模型上的得分矩阵
2. 每题通过率 (score >= 0.99 算通过) + 区分度指标
3. 无区分度题标记 (全对 / 全错) — 建议剔除或重设计

区分度指标 (简化版项目分析):
- 通过率 P = 通过模型数 / 参与模型数
- 有效区间: 0.2 <= P <= 0.8 (有梯度)
- P = 1.0 → 全对, 无区分度 (太易)
- P = 0.0 → 全错, 可能题目有问题 (或超纲)
- 标准差 sd: 越大区分度越高

用法 (生产, 读库):
    cd /opt/aimc && python scripts/calibrate_question_bank.py [--bank 2026-12-05.1]

用法 (本地, 指定 sqlite 路径):
    python scripts/calibrate_question_bank.py --db /path/to/aimc.db

输出纯文本报告; --json 输出机器可读 (供后续自动剔除)。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

# 区分度判定阈值
PASS_SCORE = 0.99          # 单题得分 >= 此值算"通过"
USEFUL_P_MIN = 0.2         # 通过率低于此 → 可能超纲/题目有问题
USEFUL_P_MAX = 0.8         # 通过率高于此 → 区分度弱 (多数模型都能过)


async def _load(db_path: str | None, bank: str | None) -> list[dict]:
    """读评测明细 (run + question 结果), 返回扁平 list."""
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    from db.models import ModelEvalRun, ModelEvalQuestionResult

    if db_path:
        url = f"sqlite+aiosqlite:///{db_path}"
    else:
        from config import settings
        url = f"sqlite+aiosqlite:///{settings.db_path}"

    eng = create_async_engine(url, echo=False, future=True)
    factory = async_sessionmaker(eng, expire_on_commit=False)
    rows: list[dict] = []
    async with factory() as s:
        stmt = (
            select(
                ModelEvalRun.id, ModelEvalRun.model, ModelEvalRun.bank_version,
                ModelEvalRun.total_score, ModelEvalRun.tier,
                ModelEvalQuestionResult.question_id, ModelEvalQuestionResult.dimension,
                ModelEvalQuestionResult.score, ModelEvalQuestionResult.errored,
                ModelEvalQuestionResult.skipped,
            )
            .join(ModelEvalQuestionResult,
                  ModelEvalQuestionResult.run_id == ModelEvalRun.id)
        )
        if bank:
            stmt = stmt.where(ModelEvalRun.bank_version == bank)
        for r in (await s.execute(stmt)).all():
            rows.append({
                "run_id": r[0], "model": r[1], "bank": r[2], "total": r[3],
                "tier": r[4], "question_id": r[5], "dimension": r[6],
                "score": float(r[7] or 0.0), "errored": bool(r[8]),
                "skipped": bool(r[9]),
            })
    await eng.dispose()
    return rows


def analyze(rows: list[dict]) -> dict:
    """算每题区分度 + 模型梯度."""
    if not rows:
        return {"questions": [], "models": [], "banks": []}

    banks = sorted({r["bank"] for r in rows})
    # 每题 × 模型 矩阵 (只统计有效作答: 非 errored 非 skipped)
    by_q: dict[str, dict[str, float]] = {}
    dims: dict[str, str] = {}
    for r in rows:
        dims[r["question_id"]] = r["dimension"]
        if r["errored"] or r["skipped"]:
            continue
        by_q.setdefault(r["question_id"], {})[r["model"]] = r["score"]

    questions = []
    for qid, model_scores in sorted(by_q.items()):
        scores = list(model_scores.values())
        n = len(scores)
        passed = sum(1 for s in scores if s >= PASS_SCORE)
        p = passed / n if n else 0.0
        mean = sum(scores) / n if n else 0.0
        var = sum((s - mean) ** 2 for s in scores) / n if n else 0.0
        sd = var ** 0.5
        if n < 2:
            verdict = "样本不足 (<2 模型)"
        elif p >= 1.0:
            verdict = "全对 — 无区分度 (太易, 建议剔除/加难)"
        elif p <= 0.0:
            verdict = "全错 — 可能超纲/题目有问题 (建议核查)"
        elif p > USEFUL_P_MAX or p < USEFUL_P_MIN:
            verdict = f"区分度弱 (通过率 {p:.0%})"
        else:
            verdict = "有效区分"
        questions.append({
            "question_id": qid, "dimension": dims.get(qid, "?"),
            "n_models": n, "pass_rate": round(p, 3), "mean": round(mean, 3),
            "sd": round(sd, 3), "verdict": verdict,
            "scores": {m: round(s, 3) for m, s in sorted(model_scores.items())},
        })

    # 模型梯度 (每模型平均分, 仅统计有效题)
    by_m: dict[str, list[float]] = {}
    for r in rows:
        if r["errored"] or r["skipped"]:
            continue
        by_m.setdefault(r["model"], []).append(r["score"])
    models = [
        {"model": m, "n_questions": len(ss),
         "mean": round(sum(ss) / len(ss), 3) if ss else 0.0}
        for m, ss in sorted(by_m.items(), key=lambda kv: -sum(kv[1]) / len(kv[1]) if kv[1] else 0)
    ]
    return {"questions": questions, "models": models, "banks": banks}


def report(res: dict) -> str:
    lines = []
    lines.append("=" * 78)
    lines.append(f"题库难度校准报告 — bank_versions: {', '.join(res['banks']) or '(无数据)'}")
    lines.append("=" * 78)

    lines.append("\n## 模型梯度 (有效题平均分, 降序)")
    for m in res["models"]:
        lines.append(f"  {m['model']:<28} {m['mean']:.3f}  ({m['n_questions']} 题)")

    lines.append("\n## 逐题区分度")
    lines.append(f"{'题号':<22}{'维度':<14}{'模型数':>5}{'通过率':>8}{'均值':>7}{'标准差':>7}  判定")
    for q in res["questions"]:
        lines.append(
            f"{q['question_id']:<22}{q['dimension']:<14}{q['n_models']:>5}"
            f"{q['pass_rate']:>8.0%}{q['mean']:>7.2f}{q['sd']:>7.2f}  {q['verdict']}"
        )

    no_disc = [q for q in res["questions"] if "无区分度" in q["verdict"]]
    all_wrong = [q for q in res["questions"] if "全错" in q["verdict"]]
    weak = [q for q in res["questions"] if "区分度弱" in q["verdict"]]
    useful = [q for q in res["questions"] if q["verdict"] == "有效区分"]
    lines.append("\n## 汇总")
    lines.append(f"  有效区分: {len(useful)} 题")
    lines.append(f"  区分度弱: {len(weak)} 题")
    lines.append(f"  全对 (无区分度, 建议剔除/加难): {len(no_disc)} 题 "
                 f"→ {[q['question_id'] for q in no_disc]}")
    lines.append(f"  全错 (建议核查): {len(all_wrong)} 题 "
                 f"→ {[q['question_id'] for q in all_wrong]}")
    lines.append("\n## 建议")
    if len(no_disc) >= len(res["questions"]) * 0.5:
        lines.append("  ⚠️ 过半题目无区分度 — 题库整体偏易, 需系统性加难")
        lines.append("     (方向: 长链推理 10+ 步 / 精确大数运算 / 需跑测试的代码 / 世界知识)")
    elif no_disc:
        lines.append(f"  剔除或加难这 {len(no_disc)} 题: "
                     f"{', '.join(q['question_id'] for q in no_disc)}")
    else:
        lines.append("  题库区分度良好")
    return "\n".join(lines)


async def main() -> None:
    ap = argparse.ArgumentParser(description="题库难度校准")
    ap.add_argument("--db", help="sqlite 路径 (默认用 settings.db_path)")
    ap.add_argument("--bank", help="只分析指定 bank_version")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args()

    rows = await _load(args.db, args.bank)
    res = analyze(rows)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=1))
    else:
        print(report(res))


if __name__ == "__main__":
    asyncio.run(main())
