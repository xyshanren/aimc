"""按当前评分逻辑重算已有评测的 tier/confidence/notes (V6.23g)。

背景 (2026-12-05): 方案 B (T0 阈值 0.85→0.92 + errored 比例惩罚) 部署时
服务未重启, 10 次评测用的是旧逻辑 — qwen3.5-4b 23% errored 仍拿 T0 + medium。
本脚本读已存的 total_score / dim_scores / errors / model_modality, 用当前
`suggest_tier` 重算并更新, 不重跑评测 (省成本, 题目级分数不变)。

用法 (生产):
    cd /opt/aimc && .venv/bin/python scripts/recompute_eval_tiers.py [--bank 2026-12-05.1] [--dry-run]

注意: 只重算 tier/confidence/group/notes — total_score / dim_scores /
单题分数不动 (那些是题目级事实, 与定级逻辑无关)。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


async def main() -> None:
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    from db.models import ModelEvalRun
    from evaluation.scoring import suggest_tier

    ap = argparse.ArgumentParser(description="按当前逻辑重算评测 tier")
    ap.add_argument("--bank", help="只处理指定 bank_version")
    ap.add_argument("--dry-run", action="store_true", help="只打印不落库")
    args = ap.parse_args()

    from config import settings
    eng = create_async_engine(f"sqlite+aiosqlite:///{settings.db_path}",
                              echo=False, future=True)
    factory = async_sessionmaker(eng, expire_on_commit=False)

    changed = 0
    async with factory() as s:
        stmt = select(ModelEvalRun)
        if args.bank:
            stmt = stmt.where(ModelEvalRun.bank_version == args.bank)
        runs = list((await s.execute(stmt)).scalars().all())
        print(f"扫描 {len(runs)} 条评测记录"
              f"{f' (bank={args.bank})' if args.bank else ''}")

        for r in runs:
            dims = json.loads(r.dim_scores) if r.dim_scores else {}
            total = r.total_score
            n_questions = 22 if r.bank_version == "2026-12-05.1" else 16
            error_rate = (r.errors / n_questions) if r.errors else 0.0
            sugg = suggest_tier(total, dims, model_modality=r.model_modality,
                                error_rate=error_rate)
            if (sugg.tier != r.tier or sugg.confidence != r.confidence):
                changed += 1
                print(f"  {r.model:<26} {r.tier}/{r.confidence} → "
                      f"{sugg.tier}/{sugg.confidence}"
                      f"{'  [err ' + format(error_rate, '.0%') + ']' if error_rate else ''}")
                if not args.dry_run:
                    r.tier = sugg.tier
                    r.group = sugg.group
                    r.confidence = sugg.confidence
                    r.notes = json.dumps(sugg.notes, ensure_ascii=False)
        if not args.dry_run and changed:
            await s.commit()
            print(f"\n已更新 {changed} 条 (tier/confidence/group/notes)")
        elif args.dry_run:
            print(f"\n[dry-run] 将更新 {changed} 条")
        else:
            print("\n无需更新")
    await eng.dispose()


if __name__ == "__main__":
    asyncio.run(main())
