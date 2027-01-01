"""统一运维入口 (dashboard/ops.py) 测试 (2027-01-01, Phase A)

覆盖:
- _timer_state: systemctl show 解析 / 失败 → available False
- _backups_local / _weekly_report_info: 文件系统解析 (tmp dir)
- _unroutable_summary / _pending_counts: DB 聚合 (in-memory sync sqlite)
- ops_status / ops_jobs: 端点返回结构 (mock 进程任务 + timer)
- ops_run_job: 外部 timer 只读 400 / 未知任务 404 / 进程内任务追加一次性 job
- publish_report._write_publish_marker: 写 .last_publish.json

跑法: python -m pytest tests/test_ops_entry.py -v
"""
import asyncio
import json
import sys
import types
from datetime import datetime, timedelta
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
        db_url = "sqlite+aiosqlite:///:memory:"
        db_path = "./data/aimc.db"
        port = 8080

    sys.modules.setdefault("config", types.ModuleType("config"))
    sys.modules["config"].settings = _MockSettings()


_install_mock_env()


@pytest.fixture
def sync_db(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.pool import StaticPool

    from db.models import Base
    import dashboard.ops as ops

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    monkeypatch.setattr(ops, "sync_engine", engine)
    return engine


def test_timer_state_parse(monkeypatch):
    import dashboard.ops as ops

    class _Proc:
        returncode = 0
        stdout = ("ActiveState=active\n"
                  "LastTriggerUSec=Thu 2026-12-31 03:30:01 CST\n"
                  "NextElapseUSecRealtime=Fri 2027-01-01 03:30:00 CST\n")
        stderr = ""

    monkeypatch.setattr(ops.subprocess, "run", lambda *a, **k: _Proc())
    st = ops._timer_state("aimc-backup.timer")
    assert st["available"] is True
    assert st["active"] == "active"
    assert "03:30:01" in st["last_trigger"]
    assert "03:30:00" in st["next_elapse"]

    class _Bad:
        returncode = 1
        stdout = ""
        stderr = "unit not found"

    monkeypatch.setattr(ops.subprocess, "run", lambda *a, **k: _Bad())
    assert ops._timer_state("nope.timer")["available"] is False


def test_external_jobs_read_only(monkeypatch):
    import dashboard.ops as ops

    monkeypatch.setattr(ops, "_timer_state", lambda unit: {
        "available": True, "active": "active",
        "last_trigger": "Thu 2026-12-31 03:30:01 CST",
        "next_elapse": "Fri 2027-01-01 03:30:00 CST",
    })
    ext = ops._external_jobs()
    assert len(ext) == 3
    assert all(j["plane"] == "systemd" and j["runnable"] is False for j in ext)
    assert all(j["health"] == "healthy" for j in ext)


def test_backups_local_and_weekly_report(tmp_path, monkeypatch):
    import dashboard.ops as ops

    bk = tmp_path / "backups"
    bk.mkdir()
    (bk / "aimc_db_20261231_033001.db.gz").write_bytes(b"x" * 10)
    (bk / "aimc_db_20270101_033001.db.gz").write_bytes(b"y" * 20)
    (bk / "scheduler_jobs_20270101_033001.db.gz").write_bytes(b"z")
    (bk / ".last_backup_ok").write_text("2027-01-01 00:17:39", encoding="utf-8")
    monkeypatch.setattr(ops, "BACKUPS_DIR", bk)
    info = ops._backups_local()
    assert info["count"] == 2
    assert info["latest"]["name"] == "aimc_db_20270101_033001.db.gz"
    assert info["latest"]["size"] == 20
    assert info["last_ok_at"] == "2027-01-01 00:17:39"
    assert info["scheduler_jobs"][0] == "scheduler_jobs_20270101_033001.db.gz"

    rp = tmp_path / "reports"
    rp.mkdir()
    (rp / "weekly-latest.md").write_text("# x", encoding="utf-8")
    (rp / "weekly_2026-12-28.md").write_text("# x", encoding="utf-8")
    (rp / ".last_publish.json").write_text(
        json.dumps({"at": "2027-01-01T09:00:03", "channel": "feishu",
                    "ok": False, "report": "weekly-latest.md"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(ops, "REPORTS_DIR", rp)
    w = ops._weekly_report_info()
    assert w["latest"] == "weekly-latest.md"
    assert w["recent"] == ["weekly_2026-12-28.md"]
    assert w["push"]["ok"] is False and w["push"]["channel"] == "feishu"


def test_unroutable_and_pending_counts(sync_db):
    from sqlalchemy.orm import Session

    import dashboard.ops as ops
    from db.models import (
        ModelCapabilitiesLog, ModelChangeSuggestion, ModelGroupMember,
        ModelRegistry, PriceChangeSuggestion, PriceSnapshot,
        PromotionReviewQueue, Channel,
    )

    with Session(sync_db) as s:
        ch = Channel(name="c1", provider="p", base_url="https://x/v1")
        s.add(ch)
        s.flush()
        s.add_all([
            ModelRegistry(model_id="covered", family="f", tier="T2",
                          status="active", modality="text"),
            ModelRegistry(model_id="qwen3-8b", family="f", tier="T2",
                          status="active", modality="text"),
            ModelRegistry(model_id="in-group", family="f", tier="T2",
                          status="active", modality="text"),
            ModelRegistry(model_id="other", family="f", tier="T2",
                          status="active", modality="text"),
            ModelRegistry(model_id="dep", family="f", tier="T2",
                          status="deprecated", modality="text"),
            ModelRegistry(model_id="qwen3-embedding-0.6b", family="f", tier="T2",
                          status="active", modality="embedding"),
            PriceSnapshot(channel_id=ch.id, model="covered"),
            PriceSnapshot(channel_id=ch.id, model="Qwen/Qwen3-8B"),
            ModelGroupMember(group_id="tier:strong", model_id="in-group",
                             is_active=1),
            ModelCapabilitiesLog(model_id="m1", field_changed="metadata",
                                 source="ai_infer", approved=0),
            ModelCapabilitiesLog(model_id="m2", field_changed="metadata",
                                 source="manual", approved=0),
            PromotionReviewQueue(provider="p", title="t", approved=0),
            ModelChangeSuggestion(model_id="m1", change_type="add_to_group",
                                  status="pending"),
            PriceChangeSuggestion(channel_id=ch.id, model="covered",
                                  status="pending"),
        ])
        s.commit()

    unr = ops._unroutable_summary()
    assert unr["a_in_group"] == ["in-group"]
    assert unr["b_other"] == ["other"]
    assert unr["c_raw_only"] == ["qwen3-8b"]
    assert unr["count"] == 3
    assert "dep" not in unr["b_other"]
    assert "qwen3-embedding-0.6b" not in unr["b_other"]

    # 2027-01-01: 三态明细 (模型/tier/状态/在组) — /api/ops/unroutable 与 summary 同源
    det = ops._unroutable_buckets()
    assert [x["model_id"] for x in det["a_in_group"]] == ["in-group"]
    assert det["a_in_group"][0]["in_group"] is True
    assert det["a_in_group"][0]["tier"] == "T2"
    assert det["b_other"][0] == {
        "model_id": "other", "tier": "T2", "status": "active", "in_group": False,
    }
    assert det["c_raw_only"][0]["model_id"] == "qwen3-8b"
    assert det["non_chat"] == 1
    assert det["count"] == 3
    ep = asyncio.run(ops.ops_unroutable())
    assert ep["count"] == 3 and len(ep["c_raw_only"]) == 1

    counts = ops._pending_counts()
    assert counts["pending_ai_infer"] == 1
    assert counts["pending_promotions"] == 1
    assert counts["pending_suggestions"] == 2  # model 1 + price 1


def test_ops_status_and_jobs(monkeypatch, sync_db):
    import dashboard.ops as ops

    monkeypatch.setattr(ops, "_process_jobs", lambda: [
        {"id": "refresh_route_cache", "name": "刷新路由缓存", "plane": "process",
         "schedule": "每 600s", "next_run": None, "runnable": True},
        {"id": "batch_crawl_glm_1800", "name": "批量采集", "plane": "process",
         "schedule": "每 1800s", "next_run": None, "runnable": True},
    ])
    monkeypatch.setattr(ops, "_external_jobs", lambda: [
        {"id": "aimc-backup.timer", "name": "DB 备份", "plane": "systemd",
         "schedule": "每日 03:30", "active": "active", "last_run": "x",
         "next_run": "y", "health": "healthy", "available": True,
         "runnable": False},
    ])
    monkeypatch.setattr(ops, "_app_version", lambda: "abc1234")
    monkeypatch.setattr(ops, "_backups_local", lambda: {"count": 2, "latest": None,
                                                        "last_ok_at": "t"})
    monkeypatch.setattr(ops, "_weekly_report_info", lambda: {"latest": None})
    monkeypatch.setattr(ops, "_unroutable_summary", lambda: {"count": 0,
                                                             "a_in_group": [],
                                                             "b_other": [],
                                                             "c_raw_only": []})
    monkeypatch.setattr(ops, "_pending_counts", lambda: {"cooldown": 0,
                                                         "needs_human": 0,
                                                         "pending_ai_infer": 0,
                                                         "pending_promotions": 0,
                                                         "pending_suggestions": 0})
    monkeypatch.setattr(ops, "_job_health_rows", lambda: {})

    st = asyncio.run(ops.ops_status())
    assert st["version"] == "abc1234"
    assert st["scheduler"]["jobs_total"] == 2
    assert st["scheduler"]["health"]["unknown"] == 2
    assert len(st["timers"]) == 1
    assert st["counts"]["pending_suggestions"] == 0
    assert st["unroutable"]["count"] == 0

    jobs = asyncio.run(ops.ops_jobs())
    assert jobs["count"] == 3
    assert len(jobs["process"]) == 2 and len(jobs["external"]) == 1
    assert jobs["process"][0]["health"] == "unknown"
    assert jobs["external"][0]["runnable"] is False


def test_ops_run_job_guards(monkeypatch):
    import dashboard.ops as ops
    from fastapi import HTTPException

    # 外部 timer 只读 → 400
    with pytest.raises(HTTPException) as ei:
        asyncio.run(ops.ops_run_job("aimc-backup.timer"))
    assert ei.value.status_code == 400

    # 调度器替身
    added = {}

    class _FakeScheduler:
        running = True
        timezone = None

        def get_job(self, job_id):
            if job_id != "refresh_route_cache":
                return None

            class _J:
                func = staticmethod(lambda: None)
                args = ()
                kwargs = {}
                name = "刷新路由缓存"
            return _J()

        def add_job(self, func, **kw):
            added.update(kw)

    fake_mod = types.SimpleNamespace(scheduler=_FakeScheduler())
    monkeypatch.setitem(sys.modules, "intelligence.scheduler", fake_mod)

    with pytest.raises(HTTPException) as ei2:
        asyncio.run(ops.ops_run_job("no_such_job"))
    assert ei2.value.status_code == 404

    res = asyncio.run(ops.ops_run_job("refresh_route_cache"))
    assert res["ok"] is True and res["scheduled"] is True
    assert added["trigger"] == "date"
    assert added["id"].startswith("manual_refresh_route_cache_")


def test_publish_marker(tmp_path, monkeypatch):
    import scripts.publish_report as pr

    monkeypatch.setattr(pr, "REPORTS_DIR", tmp_path)
    pr._write_publish_marker("feishu", False, tmp_path / "weekly-latest.md")
    data = json.loads((tmp_path / ".last_publish.json").read_text(encoding="utf-8"))
    assert data["ok"] is False and data["channel"] == "feishu"
    assert data["report"] == "weekly-latest.md"
    assert "at" in data


def test_classify_health_period_aware():
    from db.job_health_ops import classify_health, interval_for_job

    assert interval_for_job("batch_crawl_glm_1800") == 1800.0
    assert interval_for_job("weekly_suggest_changes") == 7 * 86400.0
    assert interval_for_job("monthly_official_audit") == 30 * 86400.0
    assert interval_for_job("refresh_route_cache") is None
    now = datetime.now()
    assert classify_health("batch_crawl_glm_1800", now - timedelta(seconds=60), now) == "healthy"
    assert classify_health("batch_crawl_glm_1800", now - timedelta(hours=2), now) == "warning"
    assert classify_health("batch_crawl_glm_1800", now - timedelta(hours=5), now) == "stale"
    assert classify_health("refresh_route_cache", now - timedelta(hours=2), now) == "healthy"
    assert classify_health("refresh_route_cache", None, now) == "unknown"
