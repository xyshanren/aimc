"""调度注册表 (V6.x 2027-01-01, Phase B: docs/dev/ops-scheduler-assessment.md §3-B)

声明式任务清单 — 进程内核心 job + 进程外 systemd timer 的单一事实源:
- `core_specs()`     进程内 APScheduler 核心 job (15 个; 采集 batch 由 sources 动态生成)
- `EXTERNAL_SPECS`   3 个 systemd timer (只读展示, 不在此触发)
- `register_core_jobs(sched)`  start_scheduler() 用它一次性注册全部核心 job

不新建调度总线: APScheduler 仍是运行时 (持久 jobstore + listener + watchdog);
本模块只是把 start_scheduler() 里 17 段命令式 add_job 收成一张表, 加任务=加一条 spec。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Optional


@dataclass(frozen=True)
class JobSpec:
    """单条调度任务声明

    - func:           进程内 job 的可调用对象 (APScheduler 要求可 pickle: 模块级函数)
    - trigger_factory: 返回 APScheduler trigger 的工厂 (注册时调用, 便于读 settings 动态值)
    - next_run_now:   注册时 next_run_time=now (balance_sync: 重启后立即跑一次)
    - external:       进程外 systemd timer 的只读元数据 {"unit": ..., "schedule": ...}
    """
    id: str
    name: str
    func: Optional[Callable] = None
    trigger_factory: Optional[Callable[[], Any]] = None
    next_run_now: bool = False
    external: Optional[dict] = None
    tags: tuple = ()


# 进程外 systemd timer (只读展示; 保持 systemd 定时触发, 不开触发 API)
EXTERNAL_SPECS: tuple[JobSpec, ...] = (
    JobSpec(id="aimc-backup.timer", name="DB 备份 → COS",
            external={"unit": "aimc-backup.timer", "schedule": "每日 03:30"}),
    JobSpec(id="aimc-ops-guard.timer", name="运行护栏 (流量/磁盘/备份心跳)",
            external={"unit": "aimc-ops-guard.timer", "schedule": "每日 09:00"}),
    JobSpec(id="aimc-weekly-report-system.timer", name="周报生成 + 推送",
            external={"unit": "aimc-weekly-report-system.timer", "schedule": "周一 09:00"}),
)


def _interval_seconds_setting(attr: str) -> Callable[[], Any]:
    """IntervalTrigger(seconds=settings.<attr>) — 注册时读 settings (动态值)"""
    def _f() -> Any:
        from apscheduler.triggers.interval import IntervalTrigger
        from config import settings
        return IntervalTrigger(seconds=getattr(settings, attr))
    return _f


def _interval(**kwargs) -> Callable[[], Any]:
    def _f() -> Any:
        from apscheduler.triggers.interval import IntervalTrigger
        return IntervalTrigger(**kwargs)
    return _f


def _cron(expr: str) -> Callable[[], Any]:
    def _f() -> Any:
        from apscheduler.triggers.cron import CronTrigger
        return CronTrigger.from_crontab(expr)
    return _f


def core_specs() -> list[JobSpec]:
    """进程内核心 job 声明 (func 延迟导入避免与 intelligence.scheduler 循环引用)"""
    from intelligence.balance_sync import BALANCE_SYNC_TICK_MINUTES, sync_account_balances
    from intelligence.channel_health import (
        account_health_log_cleanup_task,
        channel_health_probe,
        cooldown_cleanup_task,
        quota_recovery_probe_task,
        transcript_log_cleanup_task,
    )
    from intelligence.promotion_cleanup import cleanup_expired_promotions_task
    from intelligence.scheduler import (
        _check_key_rotation_task,
        _cross_source_detection_task,
        _monthly_official_audit_task,
        _refresh_route_cache,
        _weekly_suggest_changes_task,
        _weekly_usage_feedback_task,
        intel_blindspot_audit_task,
    )
    from intelligence.v44_alerts import check_all_alerts

    return [
        JobSpec(id="refresh_route_cache", name="刷新路由缓存",
                func=_refresh_route_cache,
                trigger_factory=_interval_seconds_setting("route_refresh_interval"),
                tags=("gateway",)),
        JobSpec(id="check_key_rotation", name="key 轮换检查",
                func=_check_key_rotation_task, trigger_factory=_interval(hours=24),
                tags=("gateway",)),
        JobSpec(id="cross_source_detection", name="跨源交叉验证",
                func=_cross_source_detection_task, trigger_factory=_interval(hours=24),
                tags=("intel",)),
        JobSpec(id="monthly_official_audit", name="月度官方源审查",
                func=_monthly_official_audit_task,
                trigger_factory=_cron("0 6 1 * *"), tags=("intel",)),
        JobSpec(id="v44_alerts_check", name="V4.4 告警检查 (配额/账号/成本)",
                func=check_all_alerts, trigger_factory=_interval(hours=6),
                tags=("alerts",)),
        JobSpec(id="weekly_suggest_changes", name="周建议生成 (方案A)",
                func=_weekly_suggest_changes_task,
                trigger_factory=_cron("0 9 * * 1"), tags=("suggestions",)),
        JobSpec(id="weekly_usage_feedback", name="周建议生成 (评测P3 用量回流)",
                func=_weekly_usage_feedback_task,
                trigger_factory=_cron("10 9 * * 1"), tags=("suggestions",)),
        JobSpec(id="channel_health_probe", name="Channel 智能探活 (基于状态机)",
                func=channel_health_probe,
                trigger_factory=_interval_seconds_setting("health_probe_interval"),
                tags=("gateway",)),
        JobSpec(id="quota_recovery_probe", name="配额桶恢复探测 (感知上游重置)",
                func=quota_recovery_probe_task,
                trigger_factory=_interval_seconds_setting("health_probe_interval"),
                tags=("gateway",)),
        JobSpec(id="cooldown_cleanup", name="Cooldown 过期清理",
                func=cooldown_cleanup_task, trigger_factory=_interval(minutes=5),
                tags=("gateway",)),
        JobSpec(id="account_health_log_cleanup", name="探活日志清理 (保留 N 天)",
                func=account_health_log_cleanup_task,
                trigger_factory=_cron("0 3 * * *"), tags=("gateway",)),
        JobSpec(id="promotion_cleanup", name="优惠情报过期清理 (保留 30 天)",
                func=cleanup_expired_promotions_task,
                trigger_factory=_cron("20 4 * * *"), tags=("intel",)),
        JobSpec(id="transcript_log_cleanup", name="转录日志清理 (保留 N 小时)",
                func=transcript_log_cleanup_task,
                trigger_factory=_interval(hours=6), tags=("gateway",)),
        JobSpec(id="balance_sync", name="账户余额 sync (deepseek 余额门, 自适应)",
                func=sync_account_balances,
                trigger_factory=_interval(minutes=BALANCE_SYNC_TICK_MINUTES),
                next_run_now=True, tags=("gateway",)),
        JobSpec(id="intel_blindspot_audit", name="情报系统盲区审计 (A-2)",
                func=intel_blindspot_audit_task,
                trigger_factory=_interval(hours=6), tags=("intel",)),
    ]


def register_core_jobs(sched) -> list[str]:
    """把 core_specs() 全部注册到 APScheduler (replace_existing=True)"""
    registered: list[str] = []
    for spec in core_specs():
        kwargs: dict[str, Any] = {
            "trigger": spec.trigger_factory(),
            "id": spec.id,
            "name": spec.name,
            "replace_existing": True,
        }
        if spec.next_run_now:
            kwargs["next_run_time"] = datetime.now(tz=sched.timezone)
        sched.add_job(spec.func, **kwargs)
        registered.append(spec.id)
    return registered


def core_job_ids() -> list[str]:
    return [s.id for s in core_specs()]


def external_job_ids() -> list[str]:
    return [s.id for s in EXTERNAL_SPECS]
