"""apply-all 不把 SKIP 的建议标 applied (2026-12-09 修复)

用户报障: 运维页「待审建议」批准 + 一键应用后建议还在。
根因 (两处叠加):
  ① P3 用量回流 (evaluation/usage_feedback) 写 remove_from_group 时 suggested_value
     留空, 而 apply_suggestions 只认 suggested_value 找组 → 返回 SKIP;
  ② POST /dashboard/api/suggestions/apply-all 丢弃返回值, 无条件把 approved 标
     applied → 看板显示"已应用"但成员没出组, 下轮周建议又生成同一条 pending。

覆盖:
1. 端点: SKIP 的建议保持 approved + 进响应 skipped, 不计入 applied_model
2. 端点: 真正改了库的建议标 applied + 成员软删; pending 的不受影响 (先批准才能应用)
3. 端点: 有应用才刷新路由缓存 (全 SKIP 不刷)
4. 全链路回归: 回流生成 → 批准 → 一键应用 → 成员出组 → 再跑回流不再生成

每用例独立临时库 (conftest 每用例后清项目模块, engine 按当前 settings 重建)。
跑法: python -m pytest tests/test_suggestions_apply_all_skip.py -q
"""

import asyncio
import os
import sys
import tempfile
import types
from datetime import datetime, timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

_TMP_DIR = tempfile.mkdtemp(prefix="aimc_applyall_")


def _install_mock_env(name: str):
    """config mock: 每用例一个独立 sqlite 文件 (互不共享, 用例无顺序依赖)"""
    db_path = os.path.join(_TMP_DIR, name + ".db")
    sys.modules.setdefault("config", types.ModuleType("config"))
    sys.modules["config"].settings = types.SimpleNamespace(
        openai_api_key="",
        openai_base_url="https://mock.local/v1",
        parse_model="gpt-4o-mini",
        crawl_enabled=False,
        aimc_master_key="a" * 64,   # 测试 master key (64 hex), 非真实凭据
        route_refresh_interval=600,
        db_url="sqlite+aiosqlite:///" + db_path,
        db_path=db_path,
        host="127.0.0.1",
        port=8080,
        log_level="info",
    )


def _client():
    import httpx
    from fastapi import FastAPI
    from dashboard.routes import router as dash_router
    app = FastAPI()
    app.include_router(dash_router)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                             base_url="http://testserver")


def _patch_refresh():
    """替换 route_engine.refresh_cache — 只记调用次数, 不让测试去加载真实路由缓存"""
    import gateway.router as gr
    calls: list[int] = []

    async def _fake():
        calls.append(1)

    gr.route_engine.refresh_cache = _fake
    return calls


async def _seed_common():
    """tier:strong + 两个老成员 (入组 60 天, 无任何用量 = 回流规则 4 的"死成员")"""
    from db.engine import async_session_factory
    from db.models import ModelGroup, ModelGroupMember

    old = datetime.now() - timedelta(days=60)
    async with async_session_factory() as s:
        s.add(ModelGroup(group_id="tier:strong", display_name="主力通用组",
                         enabled=1, sort_order=20))
        s.add(ModelGroupMember(
            id=11, group_id="tier:strong", model_id="dead-member",
            priority=150, weight=1.0, added_by="manual", is_active=1, created_at=old))
        s.add(ModelGroupMember(
            id=12, group_id="tier:strong", model_id="pending-member",
            priority=155, weight=1.0, added_by="manual", is_active=1, created_at=old))
        await s.commit()


async def _seed_suggestions():
    """A=遗留形态(空 suggested_value, 组名在 based_on) / B=非活跃成员 / C=组不存在 / D=未批准"""
    from db.engine import async_session_factory
    from db.models import ModelChangeSuggestion

    async with async_session_factory() as s:
        s.add(ModelChangeSuggestion(
            id=1, model_id="dead-member", change_type="remove_from_group",
            suggested_value="", current_value="tier:strong",
            based_on='{"source": "usage_feedback", "group_id": "tier:strong"}',
            status="approved", confidence=0.5))
        s.add(ModelChangeSuggestion(
            id=2, model_id="ghost-model", change_type="remove_from_group",
            suggested_value="tier:strong", status="approved", confidence=0.5))
        s.add(ModelChangeSuggestion(
            id=3, model_id="any-model", change_type="remove_from_group",
            suggested_value="tier:gone", status="approved", confidence=0.5))
        s.add(ModelChangeSuggestion(
            id=4, model_id="pending-member", change_type="remove_from_group",
            suggested_value="tier:strong", status="pending", confidence=0.5))
        await s.commit()


async def _apply_all():
    async with _client() as c:
        resp = await c.post("/dashboard/api/suggestions/apply-all",
                            json={"min_confidence": 0.0, "reviewed_by": "dashboard_user"})
        assert resp.status_code == 200, resp.text
        return resp.json()


def test_apply_all_keeps_skipped_suggestions_approved():
    _install_mock_env("skip")
    calls = _patch_refresh()

    async def run():
        from db.init_db import init_db
        from db.engine import async_session_factory
        from db.models import ModelChangeSuggestion, ModelGroupMember

        await init_db()
        await _seed_common()
        await _seed_suggestions()

        data = await _apply_all()
        assert data["applied_model"] == 1, data
        assert data["errors"] == [], data
        assert len(data["skipped"]) == 2, data
        assert any("ghost-model" in x for x in data["skipped"])
        assert any("tier:gone" in x for x in data["skipped"])
        assert calls == [1], "有应用应刷新路由缓存一次"

        async with async_session_factory() as s:
            a = await s.get(ModelChangeSuggestion, 1)
            b = await s.get(ModelChangeSuggestion, 2)
            c = await s.get(ModelChangeSuggestion, 3)
            d = await s.get(ModelChangeSuggestion, 4)
            assert a.status == "applied" and a.applied_at is not None
            assert b.status == "approved" and b.applied_at is None, \
                "SKIP 的建议不能标 applied (原 bug: 成员没出组却显示已应用)"
            assert c.status == "approved" and c.applied_at is None
            assert d.status == "pending", "未批准的建议不受一键应用影响"
            assert (await s.get(ModelGroupMember, 11)).is_active == 0, "真正应用的建议应软删成员"
            assert (await s.get(ModelGroupMember, 12)).is_active == 1, "pending 建议对应成员不应被动"

    asyncio.run(run())


def test_apply_all_all_skipped_refreshes_nothing():
    _install_mock_env("allskip")
    calls = _patch_refresh()

    async def run():
        from db.init_db import init_db
        await init_db()
        await _seed_common()
        await _seed_suggestions()
        from db.engine import async_session_factory
        from db.models import ModelChangeSuggestion
        async with async_session_factory() as s:
            (await s.get(ModelChangeSuggestion, 1)).status = "rejected"  # 只留 B/C 两条 SKIP
            await s.commit()

        data = await _apply_all()
        assert data["applied_model"] == 0 and data["applied_group"] == 0, data
        assert len(data["skipped"]) == 2, data
        assert calls == [], "什么都没应用不应刷路由缓存"

    asyncio.run(run())


def test_usage_feedback_suggestion_survives_full_cycle():
    """全链路回归: 回流生成 → 批准 → 一键应用 → 成员真出组 → 再跑回流零建议"""
    _install_mock_env("cycle")
    _patch_refresh()

    async def run():
        from db.init_db import init_db
        from db.engine import async_session_factory
        from db.models import ModelGroupMember, ModelChangeSuggestion
        from evaluation.usage_feedback import generate_suggestions

        await init_db()
        await _seed_common()

        hits = await generate_suggestions(apply=True)
        assert {h.model for h in hits} == {"dead-member", "pending-member"}, hits
        assert all(h.suggested_value == "tier:strong" for h in hits), hits

        async with _client() as c:
            resp = await c.get("/dashboard/api/suggestions?status=pending")
            pending = resp.json()["model"]
            assert len(pending) == 2, pending
            sid = next(x["id"] for x in pending if x["model_id"] == "dead-member")
            resp = await c.post("/dashboard/api/suggestions/model/%d/approve" % sid,
                                json={"reviewed_by": "dashboard_user"})
            assert resp.status_code == 200, resp.text

        data = await _apply_all()
        assert data["applied_model"] == 1 and data["skipped"] == [], data

        async with async_session_factory() as s:
            assert (await s.get(ModelGroupMember, 11)).is_active == 0, "批准+应用后成员应真出组"
            assert (await s.get(ModelChangeSuggestion, sid)).status == "applied"

        # 原 bug 在这里露馅: 成员没出组 → 每周一重新生成同一条 pending
        again = await generate_suggestions(apply=True)
        assert [h.model for h in again] == ["pending-member"], again

    asyncio.run(run())


def _js_function(src: str, name: str) -> str:
    """截取 app.js 顶层函数体 (列首 '}' 即函数结束)"""
    start = src.index("async function " + name + "(")
    return src[start:src.index("\n}\n", start)]


def test_frontend_ops_card_wiring():
    """前端接线 (源码断言, 与 test_v617d 的前端断言同款):
    待审卡显示变更+原因 / 已批准待应用提示 / 三个动作后刷 badge 且请求异常不静默"""
    src = (PROJECT_ROOT / "dashboard" / "static" / "app.js").read_text(encoding="utf-8")
    list_fn = _js_function(src, "loadSuggestionsList")
    assert "_suggestionChangeText(s)" in list_fn, "每行应显示变更内容"
    assert "s.reason" in list_fn, "每行应显示建议理由"
    assert "status=approved" in list_fn and "已批准待应用" in list_fn, \
        "应提示已批准待应用条数 (否则看不出「一键应用」有没有对象)"
    for name in ("approveSuggestion", "rejectSuggestion", "applyAllSuggestions"):
        body = _js_function(src, name)
        assert "refreshBadges()" in body, name + " 动作后应同步刷顶栏 badge"
        assert "catch (e)" in body, name + " 请求异常应显式提示而非静默"
    assert "data.skipped" in src, "应用结果应展示后端 skipped 列表"
