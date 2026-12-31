"""建议中心多源统合 (dashboard/suggestions_unified.py) 测试 (2026-12-31)

覆盖:
- list_unified: model/group/price 三源归一 (source/title/detail/origin/apply_mode), 按 confidence 降序
- approve_unified: model/group → approved (两步); price → 立即写价行 + approved
- reject_unified: 只标记, 不动价行
- 未知 source → ValueError; 不存在的 id → KeyError

跑法: python -m pytest tests/test_suggestions_unified.py -v
"""
import asyncio
import json
import sys
import types
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


def _install_mock_env():
    class _MockSettings:
        openai_api_key = "sk-test"
        openai_base_url = "https://mock.local/v1"
        parse_model = "gpt-4o-mini"
        parse_confidence_threshold = 0.6
        crawl_enabled = True
        aimc_master_key = "test-key"
        route_refresh_interval = 600
        db_url = "sqlite+aiosqlite:///:memory:"
        db_path = "./data/aimc.db"

    sys.modules.setdefault("config", types.ModuleType("config"))
    sys.modules["config"].settings = _MockSettings()


_install_mock_env()


@pytest.fixture()
async def db_session():
    """每用例独立 in-memory 库 (与 test_intel_price_suggestion_api 同模式)"""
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
        yield session
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        await engine.dispose()


async def _seed(session):
    from db.models import (
        Channel, ModelChangeSuggestion, GroupChangeSuggestion,
        PriceChangeSuggestion,
    )

    ch = Channel(name="unit_channel", provider="unit", base_url="https://u.example/v1")
    session.add(ch)
    await session.flush()
    session.add(ModelChangeSuggestion(
        model_id="unit-model-a", change_type="remove_from_group",
        suggested_value="tier:balanced", current_value="tier:balanced",
        reason="weekly rule", confidence=0.8,
        based_on=json.dumps({"rule": "remove_from_group"}),
        status="pending",
    ))
    session.add(ModelChangeSuggestion(
        model_id="unit-model-b", change_type="add_to_group",
        suggested_value="tier:strong", current_value=None,
        reason="usage feedback", confidence=0.9,
        based_on=json.dumps({"source": "usage_feedback"}),
        status="pending",
    ))
    session.add(GroupChangeSuggestion(
        group_id="tier:unit", change_type="merge",
        target_groups="tier:strong", reason="low usage", confidence=0.7,
        based_on=json.dumps({"rule": "merge_groups"}),
        status="pending",
    ))
    session.add(PriceChangeSuggestion(
        channel_id=ch.id, model="unit-model-a", price_type="normal",
        time_range="全天", input_price=1.0, output_price=2.0,
        old_input_price=0.0, old_output_price=0.0,
        source="crawler", confidence=0.6, status="pending",
    ))
    await session.commit()
    return ch.id


def test_list_unified_three_sources(db_session):
    from dashboard.suggestions_unified import list_unified

    async def _run():
        await _seed(db_session)
        return await list_unified(db_session, status="pending", source="all")

    items = asyncio.run(_run())
    assert len(items) == 4
    by_source = {}
    for it in items:
        by_source.setdefault(it["source"], []).append(it)
    assert set(by_source) == {"model", "group", "price"}
    # model: usage_feedback 来源识别 + 两条按 confidence 降序
    model_items = by_source["model"]
    assert [m["confidence"] for m in model_items] == [0.9, 0.8]
    assert model_items[0]["origin"] == "usage_feedback"
    assert model_items[0]["detail"] == "加入 tier:strong"
    assert model_items[0]["apply_mode"] == "approve_then_apply"
    assert model_items[1]["detail"] == "移出 tier:balanced"
    # group
    g = by_source["group"][0]
    assert g["target"] == "tier:unit" and "tier:strong" in g["detail"]
    # price
    p = by_source["price"][0]
    assert p["apply_mode"] == "approve_applies_now"
    assert "unit_channel" in p["title"]
    assert "0/0 → 1/2" in p["detail"]

    async def _only_price():
        return await list_unified(db_session, status="pending", source="price")

    only_price = asyncio.run(_only_price())
    assert len(only_price) == 1 and only_price[0]["source"] == "price"
    with pytest.raises(ValueError):
        asyncio.run(list_unified(db_session, status="pending", source="nope"))


def test_approve_unified_model_and_price(db_session):
    from dashboard.suggestions_unified import list_unified, approve_unified
    from db.models import ModelChangeSuggestion
    from db import crud, price_suggestions as ps

    async def _run():
        ch_id = await _seed(db_session)
        items = await list_unified(db_session, status="pending")
        model_item = next(i for i in items if i["source"] == "model")
        price_item = next(i for i in items if i["source"] == "price")

        # model: 批准 → approved (两步)
        res = await approve_unified(db_session, "model", model_item["id"], "tester")
        row = await db_session.get(ModelChangeSuggestion, model_item["id"])
        assert res["status"] == "approved"
        assert res["apply_mode"] == "approve_then_apply"
        assert row.status == "approved" and row.reviewed_by == "tester"
        with pytest.raises(ValueError):
            await approve_unified(db_session, "model", model_item["id"], "tester")

        # price: 批准 → 立即写价行
        res2 = await approve_unified(db_session, "price", price_item["id"], "tester")
        assert res2["status"] == "approved" and res2["applied"] is True
        rows = await ps.list_suggestions(db_session, status="approved")
        assert any(r[0].id == price_item["id"] for r in rows)
        snaps = await crud.get_normal_price_rows(db_session, ch_id)
        assert len(snaps) == 1 and snaps[0].model == "unit-model-a"
        assert snaps[0].input_price == 1.0 and snaps[0].output_price == 2.0

        with pytest.raises(KeyError):
            await approve_unified(db_session, "model", 999999, "tester")
        with pytest.raises(ValueError):
            await approve_unified(db_session, "nope", 1, "tester")

    asyncio.run(_run())


def test_reject_unified(db_session):
    from dashboard.suggestions_unified import list_unified, reject_unified
    from db import crud

    async def _run():
        ch_id = await _seed(db_session)
        items = await list_unified(db_session, status="pending")
        model_item = next(i for i in items if i["source"] == "model")
        group_item = next(i for i in items if i["source"] == "group")
        price_item = next(i for i in items if i["source"] == "price")

        r1 = await reject_unified(db_session, "model", model_item["id"], "tester")
        r2 = await reject_unified(db_session, "group", group_item["id"], "tester")
        r3 = await reject_unified(db_session, "price", price_item["id"], "tester", note="错价")
        assert r1["status"] == "rejected"
        assert r2["status"] == "rejected"
        assert r3["status"] == "rejected"
        snaps = await crud.get_normal_price_rows(db_session, ch_id)
        assert snaps == []
        with pytest.raises(KeyError):
            await reject_unified(db_session, "price", 999999, "tester")

    asyncio.run(_run())
