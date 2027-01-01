"""统一运维入口 (V6.x 2027-01-01, Phase A: docs/dev/ops-scheduler-assessment.md §3-A)

- GET  /api/ops/status         系统总览 (单端点聚合: 调度器 / 外部 timer 只读 / 备份 / 周报 / 待处理 / 观察)
- GET  /api/ops/jobs           统一任务清单 (进程内 APScheduler + 3 个 systemd timer 只读)
- GET  /api/ops/backups        本地备份 + COS 列表 + 心跳
- POST /api/ops/jobs/{id}/run  进程内任务立即执行 (外部 systemd timer 只读, 不给触发)

外部 systemd timer 只读展示 (用户 2027-01-01 拍板: 保持 systemd 定时触发, 不开触发 API)。
本模块不写库、不改路由; 仅 POST run 会往 APScheduler 追加一次性 job。
DB 读用同步 Session.query (与 db/job_health_ops.py 同款口径; 表都很小, 阻塞可忽略)。
"""
from __future__ import annotations

import json
import logging
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException

from db.engine import sync_engine
from db.job_health_ops import classify_health
from db.models import (
    JobHealth,
    ModelCapabilitiesLog,
    ModelChangeSuggestion,
    ModelGroupMember,
    ModelRegistry,
    PriceChangeSuggestion,
    PriceSnapshot,
    PromotionReviewQueue,
    SettingsRuntime,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/dashboard", tags=["ops"])

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BACKUPS_DIR = PROJECT_ROOT / "backups"
REPORTS_DIR = PROJECT_ROOT / "reports"
LAST_BACKUP_FILE = ".last_backup_ok"
PUBLISH_MARKER = ".last_publish.json"

# 进程外 systemd timer (只读展示; 单一事实源 = intelligence/job_registry.py EXTERNAL_SPECS)
from intelligence.job_registry import EXTERNAL_SPECS as _EXTERNAL_SPECS

EXTERNAL_TIMERS = [
    {"id": s.id, "name": s.name, "schedule": (s.external or {}).get("schedule", "")}
    for s in _EXTERNAL_SPECS
]
_EXTERNAL_IDS = {t["id"] for t in EXTERNAL_TIMERS}


def _iso(dt) -> Optional[str]:
    return dt.isoformat() if dt is not None else None


def _iso_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts).isoformat(timespec="seconds")


def _app_version() -> Optional[str]:
    """git 短 commit (best-effort; 非 git 环境返回 None)"""
    try:
        proc = subprocess.run(
            ["git", "-C", str(PROJECT_ROOT), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=3,
        )
        if proc.returncode == 0:
            return proc.stdout.strip() or None
    except Exception:  # noqa: BLE001
        pass
    return None


def _timer_state(unit: str) -> dict:
    """只读读 systemd timer 状态 (systemctl show; 非 systemd 环境返回 available=False)"""
    try:
        proc = subprocess.run(
            ["systemctl", "show", unit,
             "--property=ActiveState,LastTriggerUSec,NextElapseUSecRealtime"],
            capture_output=True, text=True, timeout=5,
        )
    except Exception as e:  # noqa: BLE001
        return {"available": False, "error": str(e)[:120]}
    if proc.returncode != 0:
        return {"available": False, "error": (proc.stderr or "")[:120]}
    props: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            props[k.strip()] = v.strip()
    return {
        "available": True,
        "active": props.get("ActiveState") or None,
        "last_trigger": props.get("LastTriggerUSec") or None,
        "next_elapse": props.get("NextElapseUSecRealtime") or None,
    }


def _process_jobs() -> list[dict]:
    """进程内 APScheduler 任务 (只读; 调度器未运行时返回 [])"""
    try:
        from intelligence.scheduler import scheduler
        if not getattr(scheduler, "running", False):
            return []
        jobs = scheduler.get_jobs()
    except Exception as e:  # noqa: BLE001
        logger.debug("读取 APScheduler jobs 失败: %s", e)
        return []
    out = []
    for j in jobs:
        trig = getattr(j, "trigger", None)
        interval = getattr(trig, "interval", None)
        if interval is not None:
            schedule = f"每 {int(interval.total_seconds())}s"
        else:
            schedule = str(trig) if trig is not None else ""
        out.append({
            "id": j.id,
            "name": getattr(j, "name", "") or j.id,
            "plane": "process",
            "schedule": schedule,
            "next_run": _iso(getattr(j, "next_run_time", None)),
            "runnable": True,
        })
    return out


def _external_jobs() -> list[dict]:
    out = []
    for t in EXTERNAL_TIMERS:
        st = _timer_state(t["id"])
        if not st.get("available"):
            health = "unknown"
        elif st.get("active") == "active":
            health = "healthy"
        else:
            health = "warning"
        out.append({
            "id": t["id"],
            "name": t["name"],
            "plane": "systemd",
            "schedule": t["schedule"],
            "active": st.get("active"),
            "last_run": st.get("last_trigger"),
            "next_run": st.get("next_elapse"),
            "health": health,
            "available": bool(st.get("available")),
            "runnable": False,
        })
    return out


def _job_health_rows() -> dict[str, JobHealth]:
    from sqlalchemy.orm import Session as _SyncSession

    with _SyncSession(sync_engine) as s:
        rows = s.query(JobHealth).all()
    return {r.job_id: r for r in rows}


def _backups_local() -> dict:
    d = BACKUPS_DIR
    db_files = []
    if d.exists():
        for f in sorted(d.glob("aimc_db_*.db.gz"),
                        key=lambda p: (p.stat().st_mtime, p.name), reverse=True):
            st = f.stat()
            db_files.append({"name": f.name, "size": st.st_size,
                             "mtime": _iso_ts(st.st_mtime)})
    hb = None
    p = d / LAST_BACKUP_FILE
    if p.exists():
        try:
            hb = p.read_text(encoding="utf-8").strip()
        except Exception:  # noqa: BLE001
            hb = None
    sched = []
    if d.exists():
        sched = sorted((f.name for f in d.glob("scheduler_jobs_*.db.gz")),
                       reverse=True)[:2]
    return {
        "dir": str(d),
        "latest": db_files[0] if db_files else None,
        "count": len(db_files),
        "files": db_files[:5],
        "scheduler_jobs": sched,
        "last_ok_at": hb,
    }


def _weekly_report_info() -> dict:
    d = REPORTS_DIR
    latest = None
    latest_mtime = None
    if d.exists():
        p = d / "weekly-latest.md"
        if p.exists():
            latest = "weekly-latest.md"
            latest_mtime = _iso_ts(p.stat().st_mtime)
    recent = []
    if d.exists():
        recent = sorted(
            (f.name for f in d.glob("weekly_*.md") if f.name != "weekly-latest.md"),
            reverse=True,
        )[:3]
    push = None
    mp = d / PUBLISH_MARKER
    if mp.exists():
        try:
            push = json.loads(mp.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            push = None
    return {
        "latest": latest,
        "latest_mtime": latest_mtime,
        "recent": recent,
        "push": push,
    }


def _cos_listing() -> dict:
    """COS 备份列表 (best-effort; 配置缺失/网络失败 → available=False)"""
    try:
        from scripts import cos_backup
        env = cos_backup._load_env(str(PROJECT_ROOT / ".env"))
        cfg = cos_backup._cfg(env)
        objs = cos_backup.list_objects(cfg, cfg["prefix"])
    except SystemExit as e:
        return {"available": False, "error": str(e)[:200]}
    except Exception as e:  # noqa: BLE001
        return {"available": False, "error": f"{type(e).__name__}: {e}"[:200]}
    objs.sort(key=lambda o: o.get("last_modified") or "", reverse=True)
    total = sum(int(o.get("size") or 0) for o in objs)
    return {
        "available": True,
        "prefix": cfg["prefix"],
        "bucket": cfg["bucket"],
        "count": len(objs),
        "total_bytes": total,
        "objects": [
            {"key": o.get("key"), "size": o.get("size"),
             "last_modified": o.get("last_modified")}
            for o in objs[:20]
        ],
    }


def _unroutable_buckets() -> dict:
    """发现但不可路由 — 三态分桶明细 (单一事实源; /api/ops/unroutable + summary 都基于它)

    A 缺价行且在活跃组 (优先处理) / B 缺价行不在任何组 / C 仅 raw 键价行 (fuzzy 可路由但
    进不了组路由候选); 非聊天类 (向量/重排/生图等) 只计数不列。
    """
    from sqlalchemy.orm import Session as _SyncSession

    from gateway.group_rules import is_chat_model

    with _SyncSession(sync_engine) as s:
        regs = s.query(ModelRegistry).all()
        prices = s.query(PriceSnapshot).all()
        member_rows = s.query(ModelGroupMember.model_id).filter(
            ModelGroupMember.is_active == 1).all()
    members = {row[0] for row in member_rows}
    canonical: set[str] = set()
    raw_tails: set[str] = set()
    for p in prices:
        for key in (p.model, p.raw_model_id):
            if key:
                low = key.lower()
                canonical.add(low)
                raw_tails.add(low.split("/")[-1])

    def _item(m) -> dict:
        return {
            "model_id": m.model_id,
            "tier": m.tier,
            "status": m.status,
            "in_group": m.model_id in members,
        }

    a: list[dict] = []
    b: list[dict] = []
    c: list[dict] = []
    non_chat = 0
    for m in regs:
        if (m.status or "active") == "deprecated":
            continue
        if not is_chat_model(m.model_id):
            non_chat += 1
            continue
        low = m.model_id.lower()
        if low in canonical:
            continue
        if low in raw_tails:
            c.append(_item(m))
            continue
        (a if m.model_id in members else b).append(_item(m))
    return {
        "a_in_group": a,
        "b_other": b,
        "c_raw_only": c,
        "non_chat": non_chat,
        "count": len(a) + len(b) + len(c),
    }


def _unroutable_summary() -> dict:
    """发现但不可路由 — 名称摘要 (ops/status 用; 与 _unroutable_buckets 同源)"""
    b = _unroutable_buckets()
    return {
        "a_in_group": [x["model_id"] for x in b["a_in_group"]],
        "b_other": [x["model_id"] for x in b["b_other"]],
        "c_raw_only": [x["model_id"] for x in b["c_raw_only"]],
        "count": b["count"],
    }


def _pending_counts() -> dict:
    from sqlalchemy.orm import Session as _SyncSession

    from gateway.cooldown import cooldown_manager

    snap = cooldown_manager.snapshot()
    cooldown = sum(1 for s in snap.values()
                   if s.get("in_cooldown") and not s.get("manual_disabled"))
    needs_human = sum(1 for s in snap.values()
                      if s.get("needs_human") and not s.get("manual_disabled"))
    with _SyncSession(sync_engine) as s:
        pending_ai = s.query(ModelCapabilitiesLog).filter_by(
            approved=0, source="ai_infer").count()
        pending_promotions = s.query(PromotionReviewQueue).filter_by(
            approved=0).count()
        pending_model = s.query(ModelChangeSuggestion).filter_by(
            status="pending").count()
        pending_price = s.query(PriceChangeSuggestion).filter_by(
            status="pending").count()
    return {
        "cooldown": cooldown,
        "needs_human": needs_human,
        "pending_ai_infer": pending_ai,
        "pending_promotions": pending_promotions,
        "pending_suggestions": pending_model + pending_price,
    }


def _config_summary() -> dict:
    """C4: 运行时配置概览 — settings_runtime 覆盖键 + 未知键漂移 (不回显值)

    优先级: settings_runtime[DB] > 环境变量 > .env > 代码默认值 (db/settings_registry.py)
    """
    from sqlalchemy.orm import Session as _SyncSession

    from db.settings_registry import RUNTIME_KEYS, WRITABLE_RUNTIME_KEYS, precedence

    with _SyncSession(sync_engine) as s:
        rows = s.query(SettingsRuntime).order_by(SettingsRuntime.key).all()
    overrides = []
    for r in rows:
        meta = RUNTIME_KEYS.get(r.key)
        overrides.append({
            "key": r.key,
            "label": meta.label if meta else None,
            "known": meta is not None,
            "writable": r.key in WRITABLE_RUNTIME_KEYS,
            "value_len": len(r.value or ""),
            "updated_at": _iso(r.updated_at),
        })
    unknown = [o["key"] for o in overrides if not o["known"]]
    return {
        "precedence": precedence(),
        "runtime_keys": len(overrides),
        "overrides": overrides,
        "unknown_keys": unknown,
    }


@router.get("/api/ops/status")
async def ops_status():
    """系统总览 — 单端点聚合 (调度器 / 外部 timer 只读 / 备份 / 周报 / 待处理 / 观察)"""
    now = datetime.now()
    health_rows = _job_health_rows()
    proc_jobs = _process_jobs()
    health_counts = {"healthy": 0, "warning": 0, "stale": 0, "unknown": 0}
    for j in proc_jobs:
        r = health_rows.get(j["id"])
        h = classify_health(j["id"], r.last_success_at if r else None, now)
        health_counts[h] += 1
    sched_running = False
    try:
        from intelligence.scheduler import scheduler
        sched_running = bool(getattr(scheduler, "running", False))
    except Exception:  # noqa: BLE001
        pass
    return {
        "version": _app_version(),
        "time": now.isoformat(timespec="seconds"),
        "scheduler": {
            "running": sched_running,
            "jobs_total": len(proc_jobs),
            "health": health_counts,
        },
        "timers": _external_jobs(),
        "backups": _backups_local(),
        "weekly_report": _weekly_report_info(),
        "counts": _pending_counts(),
        "unroutable": _unroutable_summary(),
        "config": _config_summary(),
    }


@router.get("/api/ops/jobs")
async def ops_jobs():
    """统一任务清单: 进程内 APScheduler + 3 个 systemd timer (只读)"""
    health_rows = _job_health_rows()
    now = datetime.now()
    proc = _process_jobs()
    for j in proc:
        r = health_rows.get(j["id"])
        j["last_run"] = _iso(r.last_run_at) if r else None
        j["last_success"] = _iso(r.last_success_at) if r else None
        j["last_error"] = (r.last_error_msg if r else None)
        j["total_runs"] = (r.total_runs if r else 0) or 0
        j["total_failures"] = (r.total_failures if r else 0) or 0
        j["health"] = classify_health(j["id"], r.last_success_at if r else None, now)
    ext = _external_jobs()
    return {"count": len(proc) + len(ext), "process": proc, "external": ext}


@router.get("/api/ops/backups")
async def ops_backups():
    """本地备份 + COS 列表 + 心跳 (COS 列表 best-effort, 失败不影响本地部分)"""
    return {"local": _backups_local(), "cos": _cos_listing()}


@router.get("/api/ops/unroutable")
async def ops_unroutable():
    """发现但不可路由 — 三态分桶明细 (模型/tier/状态/在组), 运维页路由健康视图

    替代旧前端 3 端点客户端合成 (registry/models + prices + registry/groups), 与
    /api/ops/status.unroutable 摘要同源 (_unroutable_buckets)。
    """
    return _unroutable_buckets()


@router.post("/api/ops/jobs/{job_id}/run")
async def ops_run_job(job_id: str):
    """进程内任务立即执行 (一次性 job); 外部 systemd timer 只读, 不支持触发"""
    if job_id in _EXTERNAL_IDS:
        raise HTTPException(
            status_code=400,
            detail="外部 systemd timer 为只读展示 (保持 systemd 定时触发), 不支持从看板/API 触发",
        )
    try:
        from intelligence.scheduler import scheduler
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"调度器不可用: {e}")
    if not getattr(scheduler, "running", False):
        raise HTTPException(status_code=503, detail="调度器未运行")
    job = scheduler.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"任务不存在: {job_id}")
    try:
        now = datetime.now(scheduler.timezone) if getattr(scheduler, "timezone", None) else datetime.now()
        one_shot_id = f"manual_{job_id}_{int(now.timestamp())}"
        scheduler.add_job(
            job.func,
            trigger="date",
            run_date=now,
            args=list(getattr(job, "args", None) or []),
            kwargs=dict(getattr(job, "kwargs", None) or {}),
            id=one_shot_id,
            name=f"[手动] {getattr(job, 'name', job_id)}",
            replace_existing=False,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("手动触发任务失败: %s err=%s", job_id, e)
        raise HTTPException(status_code=500, detail=f"触发失败: {e}")
    return {"ok": True, "job_id": job_id, "one_shot_id": one_shot_id, "scheduled": True}
