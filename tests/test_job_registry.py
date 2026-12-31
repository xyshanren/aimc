"""调度注册表 (intelligence/job_registry.py) 测试 (2027-01-01, Phase B)

覆盖:
- core_specs: 15 条核心 job, id 唯一, func 可调用, trigger_factory 返回 APScheduler trigger
- EXTERNAL_SPECS: 3 个 systemd timer, 带 unit + schedule, 无 func (只读)
- register_core_jobs: 逐条 add_job (replace_existing=True), balance_sync 带 next_run_time
- ops.EXTERNAL_TIMERS 与注册表同源

跑法: python -m pytest tests/test_job_registry.py -v
"""
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent.resolve()
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _install_mock_env():
    class _MockSettings:
        openai_api_key = "sk-test"
        openai_base_url = "https://mock.local/v1"
        parse_model = "gpt-4o-mini"
        parse_confidence_threshold = 0.6
        crawl_enabled = True
        aimc_master_key = "test-key"
        route_refresh_interval = 600
        health_probe_interval = 60
        db_url = "sqlite+aiosqlite:///:memory:"
        db_path = "./data/aimc.db"
        port = 8080
        max_fallback_retries = 0

    sys.modules.setdefault("config", types.ModuleType("config"))
    sys.modules["config"].settings = _MockSettings()


_install_mock_env()


def test_core_specs_unique_and_callable():
    from apscheduler.triggers.base import BaseTrigger

    from intelligence.job_registry import core_specs

    specs = core_specs()
    assert len(specs) == 15
    ids = [s.id for s in specs]
    assert len(set(ids)) == len(ids), f"核心 job id 重复: {ids}"
    for s in specs:
        assert callable(s.func), f"{s.id} func 不可调用"
        assert callable(s.trigger_factory), f"{s.id} 缺 trigger_factory"
        trig = s.trigger_factory()
        assert isinstance(trig, BaseTrigger), f"{s.id} trigger 类型异常: {type(trig)}"
        assert s.name
    # 关键 id 存在 (与历史 job_health 行兼容)
    for must in ("refresh_route_cache", "channel_health_probe", "weekly_suggest_changes",
                 "weekly_usage_feedback", "balance_sync", "intel_blindspot_audit"):
        assert must in ids


def test_external_specs():
    from intelligence.job_registry import EXTERNAL_SPECS, external_job_ids

    assert len(EXTERNAL_SPECS) == 3
    assert set(external_job_ids()) == {
        "aimc-backup.timer", "aimc-ops-guard.timer", "aimc-weekly-report-system.timer",
    }
    for s in EXTERNAL_SPECS:
        assert s.func is None and s.trigger_factory is None
        assert s.external and s.external.get("unit") == s.id
        assert s.external.get("schedule")


def test_register_core_jobs():
    from intelligence.job_registry import core_specs, register_core_jobs

    added = {}

    class _FakeScheduler:
        timezone = None

        def add_job(self, func, **kwargs):
            added[kwargs["id"]] = (func, kwargs)

    ids = register_core_jobs(_FakeScheduler())
    assert len(ids) == 15
    assert set(added) == set(ids)
    for jid, (func, kw) in added.items():
        assert callable(func)
        assert kw["replace_existing"] is True
        assert kw["name"]
        assert "trigger" in kw
    # balance_sync 重启后立即跑一次
    assert "next_run_time" in added["balance_sync"][1]
    for jid in added:
        if jid != "balance_sync":
            assert "next_run_time" not in added[jid][1]
    assert {s.id for s in core_specs()} == set(ids)


def test_ops_external_timers_same_source():
    import dashboard.ops as ops
    from intelligence.job_registry import external_job_ids

    assert [t["id"] for t in ops.EXTERNAL_TIMERS] == external_job_ids()
    assert all(t["schedule"] for t in ops.EXTERNAL_TIMERS)
