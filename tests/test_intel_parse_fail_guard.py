"""解析失败护栏 (V6.23): 同一变化连续解析失败 N 次自动放弃并提交 hash

背景 (2026-12-04 生产实证): stepfun news 页每次抓取 hash 都不同 (相似度
0.14~0.19) 但 AI 持续提取不出优惠 → "保留旧 hash 下轮重试" 变成每小时
无限重试, 白烧解析调用 + last_check_at 永不更新 (盲区审计误判源失联)。

护栏: 解析失败时 parse_fail_count += 1; 达到 settings.parse_fail_abandon_threshold
后提交 hash 放弃该次变化并清零计数。放弃的是"这一版页面", 真出新内容时 hash
又变 → 重新触发解析, 不吞真实变化。
"""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


def _make_source():
    return SimpleNamespace(
        provider="stepfun",
        url="https://platform.stepfun.com/news",
        source_type="announcement",
        api_endpoint=None,
        api_key_from=None,
        poll_interval=3600,
    )


@pytest.fixture
def parse_fail_env(monkeypatch):
    """crawl_enabled=True + 全链路打桩到 handle_parse_result"""
    from config import settings

    monkeypatch.setattr(settings, "crawl_enabled", True, raising=False)

    calls = {"fetch": 0, "changed": 0, "commit": 0, "parse_result": False}

    async def _fake_fetch(url, **kw):
        calls["fetch"] += 1
        return "<html><body>" + "Step Plan 订阅套餐" * 500 + "</body></html>", None

    async def _fake_has_changed(source, content, *, commit=True):
        calls["changed"] += 1
        return True

    async def _fake_commit_hash(source, content):
        calls["commit"] += 1

    async def _fake_parse_result(content, source):
        return calls["parse_result"]

    import intelligence.fetcher as fetcher_mod
    import intelligence.healer as healer_mod
    import intelligence.differ as differ_mod

    monkeypatch.setattr(fetcher_mod, "fetch_page_with_error", _fake_fetch)
    monkeypatch.setattr(differ_mod, "has_changed", _fake_has_changed)
    monkeypatch.setattr(differ_mod, "commit_source_hash", _fake_commit_hash)
    monkeypatch.setattr(healer_mod, "handle_parse_result", _fake_parse_result)

    return calls, monkeypatch


def test_parse_fail_below_threshold_keeps_hash(parse_fail_env, monkeypatch):
    """失败次数 < 阈值 → 保留旧 hash, 不提交 (下轮重试)"""
    from config import settings
    monkeypatch.setattr(settings, "parse_fail_abandon_threshold", 5, raising=False)

    calls, _ = parse_fail_env
    calls["parse_result"] = False

    async def _fake_increment_parse_fail(source):
        return 2  # 还没到 5

    import intelligence.scheduler as sched_mod
    import intelligence.differ as differ_mod
    monkeypatch.setattr(differ_mod, "_increment_parse_fail", _fake_increment_parse_fail)

    from intelligence.scheduler import _run_source_task
    asyncio.run(_run_source_task(_make_source()))

    assert calls["commit"] == 0, "未达阈值不得提交 hash (保留旧 hash 下轮重试)"


def test_parse_fail_at_threshold_abandons(parse_fail_env, monkeypatch):
    """失败次数达到阈值 → 提交 hash 放弃该变化 + 清零计数"""
    from config import settings
    monkeypatch.setattr(settings, "parse_fail_abandon_threshold", 5, raising=False)

    calls, _ = parse_fail_env
    calls["parse_result"] = False
    reset = {"called": 0}

    async def _fake_increment_parse_fail(source):
        return 5  # 到达阈值

    async def _fake_reset(source):
        reset["called"] += 1

    import intelligence.scheduler as sched_mod
    import intelligence.differ as differ_mod
    monkeypatch.setattr(differ_mod, "_increment_parse_fail", _fake_increment_parse_fail)
    monkeypatch.setattr(differ_mod, "reset_parse_fail_count", _fake_reset)

    from intelligence.scheduler import _run_source_task
    asyncio.run(_run_source_task(_make_source()))

    assert calls["commit"] == 1, "达到阈值应提交 hash 放弃该变化"
    assert reset["called"] == 1, "放弃后应清零失败计数"


def test_parse_success_commits_without_fail_count(parse_fail_env, monkeypatch):
    """解析成功 → 直接提交 hash, 不经过失败计数路径"""
    from config import settings
    monkeypatch.setattr(settings, "parse_fail_abandon_threshold", 5, raising=False)

    calls, _ = parse_fail_env
    calls["parse_result"] = True
    increment = {"called": 0}

    async def _fake_increment_parse_fail(source):
        increment["called"] += 1
        return 1

    import intelligence.differ as differ_mod
    monkeypatch.setattr(differ_mod, "_increment_parse_fail", _fake_increment_parse_fail)

    from intelligence.scheduler import _run_source_task
    asyncio.run(_run_source_task(_make_source()))

    assert calls["commit"] == 1, "解析成功应提交 hash"
    assert increment["called"] == 0, "成功路径不得走失败计数"


def test_parse_fail_guard_increments_and_resets_via_db(tmp_path, monkeypatch):
    """端到端: _increment_parse_fail 写 DB, reset 清零 (真实 DB 路径)"""
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

    db_file = tmp_path / "guard.db"
    eng = create_async_engine(f"sqlite+aiosqlite:///{db_file}", echo=False, future=True)
    factory = async_sessionmaker(eng, expire_on_commit=False)

    import db.engine as dbeng
    monkeypatch.setattr(dbeng, "async_session_factory", factory)

    async def _setup():
        from db.models import Base
        async with eng.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    asyncio.run(_setup())

    async def _seed():
        from db.models import IntelSource
        async with factory() as session:
            session.add(IntelSource(
                provider="stepfun",
                source_type="announcement",
                url="https://platform.stepfun.com/news",
                poll_interval=3600,
                status="active",
            ))
            await session.commit()

    asyncio.run(_seed())

    from intelligence.differ import _increment_parse_fail, reset_parse_fail_count

    src = _make_source()
    assert asyncio.run(_increment_parse_fail(src)) == 1
    assert asyncio.run(_increment_parse_fail(src)) == 2
    asyncio.run(reset_parse_fail_count(src))
    assert asyncio.run(_increment_parse_fail(src)) == 1, "清零后重新计数"

    asyncio.run(eng.dispose())