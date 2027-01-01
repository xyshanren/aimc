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


# ============================================================
# C2 (2027-01-01): promotion / capability 两源并入统一建议中心
# ============================================================

async def _seed_review_sources(session):
    """promotion_review_queue 3 行 (pending/approved/rejected) + model_capabilities_log 4 行"""
    from db.models import PromotionReviewQueue, ModelCapabilitiesLog

    promo_raw = json.dumps({
        "is_promotion": True, "confidence": 0.45, "title": "unit promo",
        "provider": "unit_provider", "summary": "低置信度活动",
        "url": "https://u.example/promo", "source_type": "web_page",
    }, ensure_ascii=False)
    session.add(PromotionReviewQueue(
        provider="unit_provider", title="unit promo", summary="低置信度活动",
        url="https://u.example/promo", confidence=0.45, raw_data=promo_raw,
        approved=0,
    ))
    session.add(PromotionReviewQueue(
        provider="unit_provider", title="old approved", summary="x",
        url="https://u.example/p2", confidence=0.5, raw_data=promo_raw,
        approved=1, action="approved",
    ))
    session.add(PromotionReviewQueue(
        provider="unit_provider", title="old rejected", summary="y",
        url="https://u.example/p3", confidence=0.5, raw_data=promo_raw,
        approved=1, action="rejected",
    ))
    session.add(ModelCapabilitiesLog(
        model_id="unit-model-c", field_changed="tier", old_value="T2", new_value="T1",
        source="ai_infer", confidence=0.75, approved=0, provider="unit_provider",
    ))
    session.add(ModelCapabilitiesLog(
        model_id="unit-model-d", field_changed="metadata", old_value=None,
        new_value='{"k": "v"}', source="ai_infer", confidence=0.5, approved=0,
    ))
    session.add(ModelCapabilitiesLog(
        model_id="unit-model-e", field_changed="tier", old_value="T2", new_value="T1",
        source="ai_infer", confidence=0.6, approved=-1,
    ))
    # manual 来源不进入待审 (自动 approved=1), 不应出现在统一列表
    session.add(ModelCapabilitiesLog(
        model_id="unit-model-f", field_changed="tier", old_value="T2", new_value="T1",
        source="manual", confidence=None, approved=1,
    ))
    await session.commit()


def test_list_unified_promotion_and_capability(db_session):
    from dashboard.suggestions_unified import list_unified

    async def _run():
        await _seed(db_session)
        await _seed_review_sources(db_session)
        return await list_unified(db_session, status="pending", source="all")

    items = asyncio.run(_run())
    by_source = {}
    for it in items:
        by_source.setdefault(it["source"], []).append(it)
    assert set(by_source) == {"model", "group", "price", "promotion", "capability"}
    assert len(by_source["promotion"]) == 1
    promo = by_source["promotion"][0]
    assert promo["title"] == "unit promo"
    assert promo["detail"] == "低置信度活动"
    assert promo["url"] == "https://u.example/promo"
    assert promo["origin"] == "unit_provider"
    assert promo["apply_mode"] == "approve_applies_now"
    assert promo["status"] == "pending"
    assert len(by_source["capability"]) == 2
    cap_tier = next(c for c in by_source["capability"] if c["change_type"] == "tier")
    assert cap_tier["target"] == "unit-model-c"
    assert "T2 → T1" in cap_tier["detail"]
    assert cap_tier["origin"] == "ai_infer"
    assert cap_tier["apply_mode"] == "approve_applies_now"
    # manual 来源 (approved=1) 不混入 pending
    assert all(c["target"] != "unit-model-f" for c in by_source["capability"])

    async def _filtered():
        rej = await list_unified(db_session, status="rejected", source="all")
        appr = await list_unified(db_session, status="approved", source="all")
        only_cap = await list_unified(db_session, status="pending", source="capability")
        only_promo = await list_unified(db_session, status="pending", source="promotion")
        return rej, appr, only_cap, only_promo

    rej, appr, only_cap, only_promo = asyncio.run(_filtered())
    assert {i["source"] for i in rej} == {"promotion", "capability"}
    assert {i["target"] for i in rej if i["source"] == "capability"} == {"unit-model-e"}
    assert [i["title"] for i in appr if i["source"] == "promotion"] == ["old approved"]
    assert len(only_cap) == 2 and len(only_promo) == 1


def test_approve_unified_promotion_and_capability(db_session, monkeypatch):
    from dashboard.suggestions_unified import list_unified, approve_unified
    from db.models import PromotionReviewQueue, ModelCapabilitiesLog

    saved = {"calls": 0}

    async def _fake_save(result, source):
        saved["calls"] += 1
        saved["title"] = result.title

    monkeypatch.setattr("intelligence.healer._save_promotion", _fake_save)
    # 避免测试环境刷新全局路由缓存
    import gateway.router as gw_router

    async def _noop_refresh(*a, **k):
        return None

    monkeypatch.setattr(gw_router.route_engine, "refresh_cache", _noop_refresh)

    async def _run():
        await _seed(db_session)
        await _seed_review_sources(db_session)
        items = await list_unified(db_session, status="pending", source="all")
        promo = next(i for i in items if i["source"] == "promotion")
        cap_tier = next(i for i in items
                        if i["source"] == "capability" and i["change_type"] == "tier")
        cap_meta = next(i for i in items
                        if i["source"] == "capability" and i["change_type"] == "metadata")

        # promotion: 批准 → 入库 (走 _save_promotion) + 队列标记 approved
        res = await approve_unified(db_session, "promotion", promo["id"], "tester")
        assert res["status"] == "approved" and res["applied"] is True
        assert saved["calls"] == 1 and saved["title"] == "unit promo"
        row = await db_session.get(PromotionReviewQueue, promo["id"])
        assert row.approved == 1 and row.action == "approved" and row.reviewed_at
        with pytest.raises(ValueError):
            await approve_unified(db_session, "promotion", promo["id"], "tester")

        # capability tier: 批准 → approved=1 + applied=True
        res2 = await approve_unified(db_session, "capability", cap_tier["id"], "tester")
        assert res2["status"] == "approved" and res2["applied"] is True
        assert res2["field_changed"] == "tier"
        log = await db_session.get(ModelCapabilitiesLog, cap_tier["id"])
        assert log.approved == 1
        with pytest.raises(ValueError):
            await approve_unified(db_session, "capability", cap_tier["id"], "tester")

        # capability metadata: 批准 → 仅结案 (applied=False)
        res3 = await approve_unified(db_session, "capability", cap_meta["id"], "tester")
        assert res3["status"] == "approved" and res3["applied"] is False

        with pytest.raises(KeyError):
            await approve_unified(db_session, "promotion", 999999, "tester")
        with pytest.raises(KeyError):
            await approve_unified(db_session, "capability", 999999, "tester")

    asyncio.run(_run())


def test_reject_unified_promotion_and_capability(db_session):
    from dashboard.suggestions_unified import list_unified, reject_unified
    from db.models import PromotionReviewQueue, ModelCapabilitiesLog

    async def _run():
        await _seed(db_session)
        await _seed_review_sources(db_session)
        items = await list_unified(db_session, status="pending", source="all")
        promo = next(i for i in items if i["source"] == "promotion")
        cap_tier = next(i for i in items
                        if i["source"] == "capability" and i["change_type"] == "tier")

        r1 = await reject_unified(db_session, "promotion", promo["id"], "tester", note="不相关")
        assert r1["status"] == "rejected"
        row = await db_session.get(PromotionReviewQueue, promo["id"])
        assert row.approved == 1 and row.action == "rejected" and row.reviewed_at
        with pytest.raises(ValueError):
            await reject_unified(db_session, "promotion", promo["id"], "tester")

        r2 = await reject_unified(db_session, "capability", cap_tier["id"], "tester")
        assert r2["status"] == "rejected"
        log = await db_session.get(ModelCapabilitiesLog, cap_tier["id"])
        assert log.approved == -1
        with pytest.raises(ValueError):
            await reject_unified(db_session, "capability", cap_tier["id"], "tester")

        with pytest.raises(KeyError):
            await reject_unified(db_session, "promotion", 999999, "tester")
        with pytest.raises(KeyError):
            await reject_unified(db_session, "capability", 999999, "tester")

    asyncio.run(_run())
