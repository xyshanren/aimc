"""评测报告 — 落库 + 查询 (看板 API / CLI 共用)

持久化走 db/models 的两张新表:
- model_eval_runs: 一轮评测的汇总 (总分/维度/定级建议/渠道)
- model_eval_question_results: 单题明细

新表由 init_db 的 Base.metadata.create_all 自动创建 (纯新增表,
无需迁移脚本, 见 docs/ops/migration.md §0 的收敛约定)。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Optional

from sqlalchemy import select

from db.engine import async_session_factory
from db.models import ModelEvalQuestionResult, ModelEvalRun
from evaluation.runner import EvalResult

logger = logging.getLogger(__name__)


def _run_row_from_result(run: ModelEvalRun) -> dict:
    return {
        "id": run.id,
        "model": run.model,
        "bank_version": run.bank_version,
        "status": run.status,
        "total_score": run.total_score,
        "tier": run.tier,
        "group": run.group,
        "confidence": run.confidence,
        "dim_scores": json.loads(run.dim_scores) if run.dim_scores else {},
        "notes": json.loads(run.notes) if run.notes else [],
        "channel_name": run.channel_name,
        "upstream_model": run.upstream_model,
        "channel_error": run.channel_error,
        "model_modality": run.model_modality,
        "errors": run.errors,
        "triggered_by": run.triggered_by,
        "created_at": run.created_at.isoformat() if run.created_at else None,
    }


async def save_run(result: EvalResult, triggered_by: str = "dashboard") -> int:
    """落库一轮评测结果, 返回 run_id."""
    summary = result.summary()
    status = "channel_error" if result.channel_error else "completed"
    async with async_session_factory() as session:
        run = ModelEvalRun(
            model=result.model,
            bank_version=result.bank_version,
            status=status,
            total_score=summary["total"],
            tier=summary["tier"],
            group=summary["group"],
            confidence=summary["confidence"],
            dim_scores=json.dumps(summary["dimension_scores"], ensure_ascii=False),
            notes=json.dumps(summary["notes"], ensure_ascii=False),
            channel_name=result.channel_name,
            upstream_model=result.upstream_model,
            channel_error=result.channel_error,
            model_modality=result.model_modality,
            errors=result.errors,
            triggered_by=triggered_by,
            created_at=datetime.now(),
        )
        session.add(run)
        await session.flush()
        for r in result.results:
            session.add(ModelEvalQuestionResult(
                run_id=run.id,
                question_id=r.question.id,
                dimension=r.question.dimension,
                score=round(r.score, 4),
                detail=r.detail[:800],
                latency_ms=r.latency_ms,
                prompt_tokens=r.prompt_tokens,
                completion_tokens=r.completion_tokens,
                skipped=1 if r.skipped else 0,
                errored=1 if r.errored else 0,
            ))
        await session.commit()
        run_id = run.id
    logger.info("评测落库: run_id=%s model=%s total=%s tier=%s",
                run_id, result.model, summary["total"], summary["tier"])
    return run_id


async def list_runs(limit: int = 50, model: Optional[str] = None) -> list[dict]:
    """最近评测轮次 (看板列表)."""
    async with async_session_factory() as session:
        stmt = select(ModelEvalRun).order_by(ModelEvalRun.id.desc()).limit(limit)
        if model:
            stmt = (select(ModelEvalRun).where(ModelEvalRun.model == model)
                    .order_by(ModelEvalRun.id.desc()).limit(limit))
        rows = list((await session.execute(stmt)).scalars().all())
        return [_run_row_from_result(r) for r in rows]


async def get_run(run_id: int) -> Optional[dict]:
    """单次评测详情 (含单题明细)."""
    async with async_session_factory() as session:
        run = (await session.execute(
            select(ModelEvalRun).where(ModelEvalRun.id == run_id)
        )).scalar_one_or_none()
        if run is None:
            return None
        data = _run_row_from_result(run)
        results = list((await session.execute(
            select(ModelEvalQuestionResult)
            .where(ModelEvalQuestionResult.run_id == run_id)
            .order_by(ModelEvalQuestionResult.id)
        )).scalars().all())
        data["questions"] = [
            {
                "question_id": q.question_id,
                "dimension": q.dimension,
                "score": q.score,
                "detail": q.detail,
                "latency_ms": q.latency_ms,
                "prompt_tokens": q.prompt_tokens,
                "completion_tokens": q.completion_tokens,
                "skipped": bool(q.skipped),
                "errored": bool(q.errored),
            }
            for q in results
        ]
        return data