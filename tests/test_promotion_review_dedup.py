"""低置信度优惠审查队列去重 (healer._alert_low_confidence) 测试 (2027-01-01)

背景: 旧去重只看 (provider, title, 24h) — AI 每次解析标题措辞会变, 同一页面
(sensenova token-plan) 被重复入队 (生产实证: 两条 pending, 同 url 不同 title)。
现在 url 也参与匹配。

覆盖:
- 同 url 不同 title → 24h 内只保留 1 条 pending
- 不同 url → 各自入队
- 同 provider 但不同 title/url → 入队

跑法: python -m pytest tests/test_promotion_review_dedup.py -v
"""
import asyncio
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent.resolve()
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture()
async def db_session():
    import warnings

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import StaticPool
    from db.models import Base

    engine = create_async_engine(
        "sqlite+aiosqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        yield session, factory
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        await engine.dispose()


def test_dedup_same_url_different_title(db_session, monkeypatch):
    from sqlalchemy import func, select
    from db.models import PromotionReviewQueue
    import db.engine as dbeng
    import intelligence.alerter as alerter
    import intelligence.healer as healer
    from schemas.intel import ParseResult

    session, factory = db_session
    monkeypatch.setattr(dbeng, "async_session_factory", factory)

    async def _noop_alert(*a, **kw):
        return None

    monkeypatch.setattr(alerter, "send_alert", _noop_alert)

    src = types.SimpleNamespace(provider="sensenova", url="https://www.sensenova.cn/token-plan")

    async def _run():
        r1 = ParseResult(is_promotion=True, confidence=0.4, title="SenseNova Token Plan 套餐订阅",
                         url="https://www.sensenova.cn/token-plan", summary="s1")
        await healer._alert_low_confidence(r1, src)
        # 同 url, 标题措辞变化 → 24h 内应去重 (旧逻辑按 title 会重复入队)
        r2 = ParseResult(is_promotion=True, confidence=0.35, title="SenseNova Token Plan 订阅套餐",
                         url="https://www.sensenova.cn/token-plan", summary="s2")
        await healer._alert_low_confidence(r2, src)
        # 不同 url → 新条目
        r3 = ParseResult(is_promotion=True, confidence=0.3, title="其他活动",
                         url="https://www.sensenova.cn/other", summary="s3")
        await healer._alert_low_confidence(r3, src)
        n = (await session.execute(
            select(func.count()).select_from(PromotionReviewQueue).where(
                PromotionReviewQueue.approved == 0))).scalar()
        return n

    assert asyncio.run(_run()) == 2
