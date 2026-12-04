"""APScheduler 定时调度器

在 FastAPI 启动时注册定时任务，同进程异步运行。

改进历史：
- 2026-07-22: 加 run_source_now 手动触发 (Phase 2A-4, 借鉴 firecrawl 异步 job 模式)
- 2026-07-22: APScheduler 改用 SQLAlchemyJobStore (Phase 2C-2)
  - 之前: MemoryJobStore（重启丢 jobs）
  - 现在: SQLite 持久化（重启任务不丢，跟 firecrawl BullMQ 思想类似）
"""

import asyncio
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_EXECUTED
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from config import settings

# V6.5: 项目根目录 (原 _weekly_suggest_changes_task 硬编码 /home/lxc/aimc,
# 换部署路径即子进程起不来 → 周建议静默断更; 相对模块定位对任意部署路径成立)
_PROJECT_ROOT = str(Path(__file__).resolve().parents[1])

logger = logging.getLogger(__name__)

# V4.8.4: 追踪 run_source_now 派发的 in-flight task, 供 shutdown 优雅等待
_inflight_tasks: set[asyncio.Task] = set()


def _jobstore_url(db_path: Path) -> str:
    """V6.16: jobstore 用独立 sqlite 文件 (data/scheduler_jobs.db), 与业务库解耦.

    历史上与业务库同文件 (aimc.db), 业务写锁持有 >5s 会把 wakeup 回调里的
    jobstore.update_job 炸成 database is locked —— 异常发生在 asyncio 回调中,
    下一次唤醒不再重排 → 全部定时任务静默停摆且无自愈 (2026-10-01 生产事故,
    探活/采集/告警/retention 全停 3.7 天, 路由请求驱动故表面无恙)。
    独立文件后 jobstore 只与自身读写竞争, 业务锁再也够不到它。
    """
    jobs_db = db_path.parent / "scheduler_jobs.db"
    return f"sqlite:///{jobs_db.as_posix()}"


def _build_scheduler() -> AsyncIOScheduler:
    """构建 scheduler (Phase 2C-2: 用 SQLAlchemyJobStore 持久化 jobs)

    重要：用 `url=` 而不是 `engine=`，因为：
    - `url=` 时 SQLAlchemyJobStore 自动建表 + 自动 commit
    - `engine=` 时不自动建表，需要手动 Base.metadata.create_all()
    """
    from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore

    # 从 settings.db_path 推导 sync sqlite URL
    # settings.db_path = './data/aimc.db' → sqlite:///./data/scheduler_jobs.db
    # (V6.16 起独立文件, 见 _jobstore_url)
    db_path = Path(settings.db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    sync_db_url = _jobstore_url(db_path)

    jobstore = SQLAlchemyJobStore(
        url=sync_db_url,
        tablename="apscheduler_jobs",
        # pysqlite 默认 busy timeout 仅 5s — 兜底偶发锁等待, 拉长到 30s
        engine_options={"connect_args": {"timeout": 30}},
    )

    scheduler = AsyncIOScheduler(jobstores={"default": jobstore})
    # 阶段2 (2026-08-14): scheduler 全局默认
    # - coalesce=True: 堆积任务合并到最新 1 次 (避免服务挂掉后补跑累积)
    # - max_instances=1: 同一 job 不并发 (避免同 provider 多 source 同时抓被限流)
    # - misfire_grace_time=300: 5 分钟内的延迟任务仍执行 (宽容)
    scheduler.job_defaults = {
        "coalesce": True,
        "max_instances": 1,
        "misfire_grace_time": 300,
    }
    return scheduler


# 模块级 scheduler 单例（持久化模式）
scheduler = _build_scheduler()

# V6.16: wakeup 断链 watchdog task 句柄 (stop_scheduler 时取消)
_watchdog_task: Optional[asyncio.Task] = None


def _prune_stale_crawl_jobs(scheduler_obj, current_job_ids: set) -> int:
    """V6.5 S12 (production-review): 清理残留的 batch_crawl_* job.

    改 poll_interval 后旧 batch_crawl_{provider}_{old_interval} 永久留在
    SQLAlchemyJobStore 继续跑 → 同源重复采集/重复入库。只保留本轮注册的
    id 集合内的采集 job, 其余 batch_crawl_* 一律移除。

    Returns:
        移除数
    """
    removed = 0
    for job in list(scheduler_obj.get_jobs()):
        if job.id.startswith("batch_crawl_") and job.id not in current_job_ids:
            try:
                scheduler_obj.remove_job(job.id)
                removed += 1
                logger.info(f"清理残留采集 job: {job.id}")
            except Exception as e:
                logger.warning(f"清理残留采集 job 失败: {job.id} ({e})")
    return removed


async def scheduler_watchdog_task(
    sched=None,
    *,
    interval_s: float = 300,
    max_lag_s: float = 600,
    alert_fn=None,
) -> None:
    """V6.16: wakeup 断链自愈 watchdog — 独立 asyncio task, 不依赖 APScheduler 自身.

    背景 (2026-10-01 生产事故): jobstore 锁异常在 AsyncIOScheduler.wakeup 回调里
    抛出时, _process_jobs 中断, 下一次唤醒不再重排 → 所有定时任务静默停摆
    (探活/采集/告警/retention 全停 3.7 天无人察觉; 路由是请求驱动的所以表面无恙)。

    机制: 正常情况下 job.next_run_time 恒在未来 (到期即被处理并顺延); 滞后超过
    max_lag_s 说明调度链已断。此时主动调 wakeup() 重新上弦 (幂等: 停旧计时器 →
    处理到期 job → 重排), 并经 send_alert 告警 (key 节流防刷屏), 恢复后自动复位。

    Args:
        sched: 目标调度器, None = 模块级单例 (测试注入替身)
        interval_s: 巡检间隔
        max_lag_s: next_run_time 滞后判定阈值 (须 > misfire_grace_time=300)
        alert_fn: 告警函数注入点, None = intelligence.alerter.send_alert
    """
    if sched is None:
        sched = scheduler
    if alert_fn is None:
        from intelligence.alerter import send_alert as alert_fn
    alerted = False
    logger.info(f"[watchdog] 已启动 (interval={interval_s}s, max_lag={max_lag_s}s)")
    while True:
        await asyncio.sleep(interval_s)
        try:
            if not sched.running:
                continue
            now = datetime.now(tz=sched.timezone)
            stale = [
                job for job in sched.get_jobs()
                if job.next_run_time and job.next_run_time < now - timedelta(seconds=max_lag_s)
            ]
        except Exception as e:
            logger.error(f"[watchdog] job 巡检失败: {e}")
            continue
        if not stale:
            if alerted:
                logger.info("[watchdog] 调度链已恢复")
                alerted = False
            continue
        logger.warning(
            f"[watchdog] {len(stale)} 个 job next_run_time 滞后 >{int(max_lag_s)}s, "
            f"wakeup 链疑似断链, 主动唤醒重排: {[j.id for j in stale][:5]}"
        )
        try:
            sched.wakeup()
        except Exception as e:
            logger.error(f"[watchdog] wakeup 重排失败: {e}")
        if not alerted:
            alerted = True
            try:
                await alert_fn(
                    f"AIMC 调度器断链自愈: {len(stale)} 个 job next_run_time 滞后"
                    f">{int(max_lag_s)}s, 已 wakeup 重排",
                    key="scheduler_watchdog",
                    silence_seconds=1800,
                )
            except Exception as e:
                logger.error(f"[watchdog] 告警发送失败: {e}")


def record_job_health_event(job_id: str, success: bool, exception=None,
                            scheduled_run_time=None) -> None:
    """轴2 (2026-11-04): job_health 写入器 (从 listener 闭包抽出, 可测试)。

    三处修复:
    ① 成功不再抹掉失败现场 — last_error_* 语义 = "最近一次失败" (旧实现成功
       清空 error 字段 → channel_health_probe 45 天 1024 次失败零可诊断性);
    ② last_duration_ms 真实耗时近似 = now - scheduled_run_time (含排队延迟;
       旧实现误填 scheduled_run_time 的 epoch 毫秒, 量级=当前时间戳不可用);
    ③ 写入失败从 print(stderr) 收编进 logger.debug (journal 噪声主源之一,
       每 job 每次 2 条 stderr)。
    sync 函数 (apscheduler listener 线程), 3 次重试对抗 async 侧长写事务。
    """
    from datetime import datetime as _dt
    import time as _time

    from db.engine import sync_engine as _sync_engine
    from db.models import JobHealth as _JobHealth
    from sqlalchemy.orm import Session as _SyncSession

    now = _dt.now()
    duration_ms = None
    if scheduled_run_time is not None:
        try:
            _aware_now = _dt.now(scheduled_run_time.tzinfo)
            duration_ms = max(0, int(
                (_aware_now - scheduled_run_time).total_seconds() * 1000))
        except Exception:
            duration_ms = None

    # busy_timeout=5s 仍不够覆盖 async 侧长写事务, 加 3 次重试 (2s 间隔)
    for attempt in range(1, 4):
        try:
            with _SyncSession(_sync_engine) as s:
                jh = s.get(_JobHealth, job_id)
                if jh is None:
                    jh = _JobHealth(job_id=job_id, total_runs=0,
                                    total_successes=0, total_failures=0)
                    s.add(jh)
                jh.last_run_at = now
                jh.total_runs = (jh.total_runs or 0) + 1
                if success:
                    jh.last_success_at = now
                    jh.total_successes = (jh.total_successes or 0) + 1
                else:
                    jh.last_error_at = now
                    jh.last_error_msg = str(exception or "unknown")[:500]
                    jh.total_failures = (jh.total_failures or 0) + 1
                jh.last_duration_ms = duration_ms
                s.commit()
            logger.debug(f"[job_health] wrote for {job_id}")
            break
        except Exception as e:
            if attempt < 3:
                _time.sleep(2)
                continue
            logger.debug(f"[job_health] 写失败 (非致命, 重试 3 次): {e}")


def _batch_job_add_kwargs(
    scheduler_obj, job_id: str, interval: int, *, now=None,
) -> dict:
    """重启时注册 batch job → 决定要不要"保留原 next_run_time"。

    背景 (2026-11-04 生产实证): `add_job(..., replace_existing=True)` 会按 trigger
    从"现在"重算 next_run_time。周级源 (benchmark 604800s) 因此只要重启间隔 < 7 天
    就永远轮不到执行 —— apscheduler_jobs 里 4 个周级 job 的 next_run_time 全部等于
    最近一次重启时刻 + 7 天, 而 lmsys/livebench/superclue 的 last_check_at 停在 10-12。

    只对 >= PRESERVE_NEXT_RUN_MIN_INTERVAL 的源生效:
    - 短间隔 job 每次重启顺延无害 (反正马上就要跑), 而集体立即补跑会在服务启动
      瞬间打出一波抓取 (17 个 provider 同时起 playwright), 得不偿失;
    - 长间隔 job 保留原计划 (仍在未来) 或立即补跑 (已过期), 保证"至少每周期跑一次"。

    Returns:
        add_job 的额外 kwargs: {} 表示维持现状; {"next_run_time": dt} 表示保留/补跑。
    """
    if interval < PRESERVE_NEXT_RUN_MIN_INTERVAL:
        return {}
    try:
        job = scheduler_obj.get_job(job_id)
    except Exception:
        return {}
    if job is None or job.next_run_time is None:
        return {}
    nrt = job.next_run_time
    tz = nrt.tzinfo
    now = now or (datetime.now(tz) if tz is not None else datetime.now())
    if tz is not None and now.tzinfo is None:
        now = now.replace(tzinfo=tz)
    return {"next_run_time": nrt if nrt > now else now}


async def start_scheduler():
    """启动情报采集调度器

    Phase 2C-2: jobs 持久化到 SQLite
    - 启动时自动 reload 上次未执行的 jobs
    - 重启服务后任务不丢（如果服务挂了，apscheduler_jobs 表里 next_run_time 仍存着）

    Phase 3.1: 调度策略优化
    - 按 source_type 推荐频率 (DEFAULT_POLL_INTERVALS) 作为 fallback
    - source.poll_interval 优先, 未填则按 type 取默认值
    - 不同 type 错开时间 (避免同时 fetch 撞限流)
    """
    from intelligence.sources import get_all_sources
    from intelligence.sources.base import DEFAULT_POLL_INTERVALS

    sources = get_all_sources()

    # 2026-11-04: 代码级停用 (source.enabled=False) 的源不注册调度 job。
    # 此前 enabled 只被 dashboard 展示用, 调度照跑 —— volcengine 垃圾源就是这样
    # 每天抓一次文档页产 pending (无渠道无 key, 产出全是空壳 metadata)。
    # 停用源仍留在 get_all_sources() 里, 保证采集管理页能看到它 (不变孤儿行)。
    code_disabled = [s for s in sources if not s.enabled]
    if code_disabled:
        logger.info(
            "跳过代码级停用源 (enabled=False): %s",
            ", ".join(f"{s.provider}/{s.source_type}" for s in code_disabled),
        )
    sources = [s for s in sources if s.enabled]

    # 阶段2 (2026-08-14): event listener + 启动调度器必须在注册/清理 job 之前。
    # 2026-11-04 实证: SQLAlchemyJobStore 要等 scheduler.start() 才把库里已持久化的
    # job 加载进调度器内存 — start() 之前 scheduler.get_job()/get_jobs() 全返回空
    # (直接访问 jobstore 却有 46 条), 导致 _batch_job_add_kwargs 的周级 next_run
    # 保留和 _prune_stale_crawl_jobs 的残留清理双双静默失效。
    def _record_job_event(event):
        """apscheduler event listener (sync): 事件解包 → record_job_health_event"""
        try:
            record_job_health_event(
                event.job_id,
                event.exception is None,
                event.exception,
                getattr(event, "scheduled_run_time", None),
            )
        except Exception as e:
            logger.debug(f"[job_health] listener 异常 (非致命): {e}")

    scheduler.add_listener(_record_job_event, EVENT_JOB_EXECUTED | EVENT_JOB_ERROR)
    scheduler.start()
    logger.info("[阶段2] 调度器已 start() — 持久化 job 已加载, 开始注册/清理")

    # 阶段2 (2026-08-14): 按 provider 合并成 batch job
    # - 每个厂商 1 个 batch job, 串联该 provider 所有 source_types
    # - 31 个 crawl_* 合并成 ~10 个 batch (deepseek/glm/qwen/siliconflow/...)
    # - 减少 apscheduler_jobs 表行数 + 减少错峰计算
    # - 保留每个 source 独立的 fire-and-forget 行为
    from collections import defaultdict
    # V4.8.3: 按 (provider, poll_interval) 分组调度, 替代旧的 min(poll_interval) 批量
    # 旧逻辑: 一个 provider 一个 batch job, 间隔=min(所有源 poll_interval)
    #   → 86400s 的 model_list 源被 900s 的 web_page 源拉低到每 15 分钟跑一次
    #   → model_list 源每天被采 96 次而非 1 次 → 无意义 401 告警刷屏
    # 新逻辑: 按 poll_interval 分组, 同间隔的源共享一个 job
    #   → 900s 源每 15 分钟跑, 86400s 源每天跑一次, 互不干扰
    by_provider_interval: dict[tuple[str, int], list] = defaultdict(list)
    for source in sources:
        interval = source.poll_interval or DEFAULT_POLL_INTERVALS.get(source.source_type, 900)
        by_provider_interval[(source.provider, interval)].append(source)

    # 删旧 per-provider batch job (一次性迁移: batch_crawl_{provider} → batch_crawl_{provider}_{interval})
    # 同时删更早的 per-source job
    for source in sources:
        for old_job_id in (
            f"crawl_{source.provider}_{source.source_type}",
            f"batch_crawl_{source.provider}",
        ):
            try:
                scheduler.remove_job(old_job_id)
            except Exception:
                pass  # job 不存在 OK

    for (provider, interval), group_sources in by_provider_interval.items():
        job_id = f"batch_crawl_{provider}_{interval}"
        # 2026-11-04: 周级 job 不因重启重锚 (否则永远轮不到执行)
        extra = _batch_job_add_kwargs(scheduler, job_id, interval)
        if extra:
            logger.info(
                "保留长间隔采集 job 原计划: %s next_run=%s",
                job_id, extra.get("next_run_time"),
            )
        scheduler.add_job(
            _run_provider_batch,
            trigger=IntervalTrigger(
                seconds=interval,
                jitter=min(300, max(1, interval // 20)),
            ),
            args=[provider, group_sources],
            id=job_id,
            name=f"批量采集: {provider} ({interval}s, {len(group_sources)} sources)",
            replace_existing=True,
            **extra,
        )
        logger.info(
            f"注册批量采集: {provider} ({len(group_sources)} sources, "
            f"间隔 {interval}s)"
        )

    # V6.5 S12 (production-review): 清理残留采集 job — 上面只删两代更旧的 id,
    # 改 poll_interval 后旧 batch_crawl_{provider}_{old_interval} 会永久留在
    # SQLAlchemyJobStore 继续跑 → 同源重复采集/重复入库。按本轮新 id 集合
    # 兜底清理一切不匹配的 batch_crawl_*。
    _prune_stale_crawl_jobs(
        scheduler,
        {f"batch_crawl_{p}_{i}" for (p, i) in by_provider_interval},
    )

    # 路由缓存定时刷新
    scheduler.add_job(
        _refresh_route_cache,
        trigger=IntervalTrigger(seconds=settings.route_refresh_interval),
        id="refresh_route_cache",
        name="刷新路由缓存",
        replace_existing=True,
    )

    # API-Sec-3 (2026-07-29): 每天扫 1 次 key 轮换 (30 天阈值)
    scheduler.add_job(
        _check_key_rotation_task,
        trigger=IntervalTrigger(hours=24),
        id="check_key_rotation",
        name="key 轮换检查",
        replace_existing=True,
    )

    # Phase 4 E3 (2026-07-29): 每天跑 1 次跨源交叉验证
    scheduler.add_job(
        _cross_source_detection_task,
        trigger=IntervalTrigger(hours=24),
        id="cross_source_detection",
        name="跨源交叉验证",
        replace_existing=True,
    )

    # Phase 4 v4.3.1 (2026-08-13): 月度跑 1 次官方源审查 (防止 commit 后漂移未察觉)
    from apscheduler.triggers.cron import CronTrigger
    scheduler.add_job(
        _monthly_official_audit_task,
        trigger=CronTrigger.from_crontab("0 6 1 * *"),  # 每月 1 日 6:00 AM
        id="monthly_official_audit",
        name="月度官方源审查",
        replace_existing=True,
    )

    # V4.4 告警检查 (2026-08-21): 每 6 小时跑 1 次配额/账号/成本告警
    # 之前 check_all_alerts 从未被注册 (死代码), 现补上调度
    from intelligence.v44_alerts import check_all_alerts
    scheduler.add_job(
        check_all_alerts,
        trigger=IntervalTrigger(hours=6),
        id="v44_alerts_check",
        name="V4.4 告警检查 (配额/账号/成本)",
        replace_existing=True,
    )

    # 方案A (2026-08-14): 每周一 09:00 跑 suggest_changes
    # 跟周报生成对齐: 周一 09:00 跑完 suggest_changes, 周报 09:00 拉取 pending 建议
    scheduler.add_job(
        _weekly_suggest_changes_task,
        trigger=CronTrigger.from_crontab("0 9 * * 1"),  # 每周一 09:00
        id="weekly_suggest_changes",
        name="周建议生成 (方案A)",
        replace_existing=True,
    )

    # 评测 P3 (2026-12-04): 每周一 09:10 跑使用数据回流修正
    # 与方案A 错开 10 分钟 (两者都读 usage_logs, 错峰避免同时压库);
    # 产出同写 model_change_suggestions (based_on 标 source=usage_feedback),
    # 建议中心审批 + apply_suggestions 应用流程完全复用。
    scheduler.add_job(
        _weekly_usage_feedback_task,
        trigger=CronTrigger.from_crontab("10 9 * * 1"),  # 每周一 09:10
        id="weekly_usage_feedback",
        name="周建议生成 (评测P3 用量回流)",
        replace_existing=True,
    )

    # V4.9 (2026-08-25): Channel 智能探活 (基于 cooldown_manager.accounts_due_for_probe)
    # 替代 V4.8.7 P7 的「失败 → 60s 后路由重试」机制
    # 间隔: AIMC_HEALTH_PROBE_INTERVAL (默认 60s), 实际只探 needs_human=False 且到期的 account
    from intelligence.channel_health import channel_health_probe, cooldown_cleanup_task
    scheduler.add_job(
        channel_health_probe,
        trigger=IntervalTrigger(seconds=settings.health_probe_interval),
        id="channel_health_probe",
        name="Channel 智能探活 (基于状态机)",
        replace_existing=True,
    )

    # V6.15 (2026-09-28): 配额桶恢复探测 — quota_exhausted 隔离桶发 1-token 真聊天,
    # 感知上游窗口重置 / 用户后台手动重置 (GET /models 探活零 token 感知不到)。
    # 调度间隔同探活; 实际节拍由 cooldown_manager._quarantine_probe 控制
    # (首探 300s, 指数退避至 1800s), 无隔离桶时本 job 零开销。
    from intelligence.channel_health import quota_recovery_probe_task
    scheduler.add_job(
        quota_recovery_probe_task,
        trigger=IntervalTrigger(seconds=settings.health_probe_interval),
        id="quota_recovery_probe",
        name="配额桶恢复探测 (感知上游重置)",
        replace_existing=True,
    )

    # V4.9: cooldown_manager.cleanup() 周期化 (调研发现从未被自动调过)
    scheduler.add_job(
        cooldown_cleanup_task,
        trigger=IntervalTrigger(minutes=5),
        id="cooldown_cleanup",
        name="Cooldown 过期清理",
        replace_existing=True,
    )

    # V4.9.1 防护 #3: account_health_log 表 retention (每天凌晨 3 点删 7 天前)
    # 防止探活日志表无限增长 (1 channel 每天 1440 条, 不清理 1 年 52 万条)
    # 注意: APScheduler 用 SQLAlchemy 持久化, 回调不能是 lambda (无法 pickle)
    # 必须用模块级函数
    from intelligence.channel_health import account_health_log_cleanup_task
    scheduler.add_job(
        account_health_log_cleanup_task,
        trigger=CronTrigger.from_crontab("0 3 * * *"),
        id="account_health_log_cleanup",
        name="探活日志清理 (保留 N 天)",
        replace_existing=True,
    )

    # Phase 3 体验 (2026-09-05): 优惠情报过期清理 (用户确认保留期 30 天)
    # 1) end_date 已过的 active/upcoming 刷成 expired; 2) expired 超 30 天物理删除
    from intelligence.promotion_cleanup import cleanup_expired_promotions_task
    scheduler.add_job(
        cleanup_expired_promotions_task,
        trigger=CronTrigger.from_crontab("20 4 * * *"),
        id="promotion_cleanup",
        name="优惠情报过期清理 (保留 30 天)",
        replace_existing=True,
    )

    # V4.9.3: request_transcripts 表 retention (每 6 小时清理超期转录)
    # 转录日志默认关闭, 只有诊断时才开启; 开启后按 retention_hours 自动清理防膨胀
    from intelligence.channel_health import transcript_log_cleanup_task
    scheduler.add_job(
        transcript_log_cleanup_task,
        trigger=IntervalTrigger(hours=6),
        id="transcript_log_cleanup",
        name="转录日志清理 (保留 N 小时)",
        replace_existing=True,
    )

    # 2026-10-20: 账户余额定期 sync (balance_cny 余额门的配套执行体, 8/14 设计
    # 遗留 — sync 脚本从未存在, 门恒未激活)。当前仅 deepseek (用户拍板)。
    # tick 1 分钟, 内部按 burn rate 自适应决定真 sync 与否 (空闲 6h 一次,
    # 有流量按 headroom 加密) — 固定 10 分钟对空闲渠道是纯噪声。
    # next_run_time=now: 重启后立即跑一次, 门即刻生效 (否则首次 sync 要等一个 tick)。
    from intelligence.balance_sync import sync_account_balances, BALANCE_SYNC_TICK_MINUTES
    scheduler.add_job(
        sync_account_balances,
        trigger=IntervalTrigger(minutes=BALANCE_SYNC_TICK_MINUTES),
        next_run_time=datetime.now(tz=scheduler.timezone),
        id="balance_sync",
        name="账户余额 sync (deepseek 余额门, 自适应)",
        replace_existing=True,
    )

    # A-2 (2026-09-08): 系统级盲区审计 — 全部在采源 7 天零变化检测 → 告警
    # 9/8 实证: 错误页被当内容 → 14 天零变化检测无任何告警; 本任务是最后防线
    scheduler.add_job(
        intel_blindspot_audit_task,
        trigger=IntervalTrigger(hours=6),
        id="intel_blindspot_audit",
        name="情报系统盲区审计 (A-2)",
        replace_existing=True,
    )

    # 轴2 补丁 (2026-11-04 晚): job_health 对账 — 死行会让"数据新鲜度"与
    # "调度任务健康"两张卡永久红/永久垃圾耗时 (job 改名/停用后旧 id 的行
    # 不再更新)。必须在全部 add_job + prune 完成之后调用 (jobstore=真实全集)。
    try:
        from db.job_health_ops import reconcile_job_health
        _removed, _cleaned = reconcile_job_health(
            {j.id for j in scheduler.get_jobs()}
        )
        if _removed or _cleaned:
            logger.info(
                "[job_health] 启动对账: 删除死行 %d (job 已不存在), 清理垃圾耗时 %d",
                _removed, _cleaned,
            )
    except Exception as e:
        logger.warning(f"[job_health] 启动对账失败 (非阻断): {e}")

    # V6.16: 断链 watchdog — 独立 asyncio task, 调度链被锁异常打断时自愈+告警
    global _watchdog_task
    _watchdog_task = asyncio.create_task(scheduler_watchdog_task(scheduler))

    logger.info(
        f"调度器已启动 (持久化模式), 共 {len(sources) + 4} 个定时任务, "
        f"jobstore={_jobstore_url(Path(settings.db_path)).replace('sqlite:///', '')}"
        f" (V6.16 独立文件, 与业务库解耦)"
    )


async def stop_scheduler():
    """停止调度器"""
    global _watchdog_task
    if _watchdog_task is not None:
        _watchdog_task.cancel()
        _watchdog_task = None
        logger.info("watchdog 已停止")
    if scheduler.running:
        scheduler.shutdown(wait=False)
        logger.info("调度器已停止")


async def wait_inflight_fetches(timeout: float = 30):
    """V4.8.4: 优雅等待 in-flight fetch task 完成 (shutdown 时调用)
    stop_scheduler 只停调度器 (不再派发新 task), 但已通过 run_source_now 或
    _run_provider_batch 派发的 task 仍在运行. 若此时直接 close_browser 会
    导致正在使用的 context/page 崩溃. 本函数给它们一个优雅退出的窗口.
    """
    if not _inflight_tasks:
        return
    logger.info(f"等待 {len(_inflight_tasks)} 个 in-flight fetch task (timeout={timeout}s)")
    try:
        await asyncio.wait_for(
            asyncio.gather(*_inflight_tasks, return_exceptions=True),
            timeout=timeout,
        )
        logger.info("所有 in-flight fetch task 已完成")
    except asyncio.TimeoutError:
        logger.warning(f"等待 in-flight task 超时 ({timeout}s), 强制取消 {len(_inflight_tasks)} 个")
        for t in list(_inflight_tasks):
            t.cancel()


async def run_source_now(provider: str) -> int:
    """立即触发指定 provider 的所有 source（不等待定时器）

    Args:
        provider: 厂商标识，如 'deepseek' / 'qwen' / 'glm'

    Returns:
        启动的 task 数量

    适用场景：
    - 改完解析逻辑想立刻验证
    - 刚加完新 source 不想等 15 分钟
    - 调试时反复触发

    借鉴：firecrawl 异步 job 模式（caller 不阻塞，task 在后台跑）
    """
    from intelligence.sources import get_source_by_provider

    sources = get_source_by_provider(provider)
    if not sources:
        logger.warning(f"手动触发失败：未知 provider '{provider}'")
        return 0
    # 2026-11-04: 代码级停用源不允许手动触发 (结构性垃圾源, 见 model_lists.py 注释)
    runnable = [s for s in sources if s.enabled]
    if not runnable:
        logger.warning(
            f"手动触发跳过：{provider} 的所有源已代码级停用 (enabled=False)"
        )
        return 0
    sources = runnable

    count = 0
    for source in sources:
        # V4.8.4: 追踪 in-flight task (旧: 纯 fire-and-forget, shutdown 无法等待)
        task = asyncio.create_task(_run_source_task(source))
        _inflight_tasks.add(task)
        task.add_done_callback(_inflight_tasks.discard)
        count += 1

    logger.info(f"手动触发 {provider}: 启动 {count} 个 task")
    return count


async def _run_provider_batch(provider: str, sources: list):
    """阶段2 (2026-08-14): 批量采集 1 个 provider 的所有 sources

    跟 _run_source_task 一样的 fire-and-forget 行为, 但:
    - 同一个 provider 的所有 source 一起触发 (announcement + model_list + price_aggregator)
    - 顺序触发 (避免同 provider 多 source 同时 fetch 撞限流)
    - 单个 source 失败不影响其他

    V6.5 S7 (production-review): 自身注册进 _inflight_tasks — 旧实现只有
    run_source_now 手动任务被登记, 定时 batch job 关停时不被 wait_inflight_fetches
    等待 → 正在抓取/落库的采集被 engine.dispose() 打断 (hash 已更新内容未入库)。

    Args:
        provider: 厂商标识 (e.g. "deepseek")
        sources: 该 provider 的 Source 列表
    """
    task = asyncio.current_task()
    if task is not None:
        _inflight_tasks.add(task)
        task.add_done_callback(_inflight_tasks.discard)
    logger.info(f"[batch_crawl_{provider}] 启动 {len(sources)} 个 source")
    for source in sources:
        try:
            await _run_source_task(source)
        except Exception as e:
            logger.warning(
                f"[batch_crawl_{provider}] source {source.provider}/{source.source_type} "
                f"失败: {e}"
            )
            # 继续下一个 source (不阻断)
            continue


async def _run_source_task(source):
    """执行单个采集源的任务

    Phase 2C-1: 接入 handle_fetch_error 告警
    - fetch 失败时调 handle_fetch_error（连续 3 次告警 + disable）
    - 外层 Exception 仍然只 log（开发者 bug 不应刷 Telegram）

    Phase 2D-2: 加 crawl_enabled 总开关
    - 试用阶段关掉 → _run_source_task 第一行 short-circuit
    - 避免刷 retry 日志 + 节省 playwright 资源

    Phase 3.6 (2026-08-06): API 结构化抽取
    - 如 source.api_endpoint 设置: 优先用 fetch_models_via_api
    - 4xx (401/403/404) → 视为不可重试, 降级到 HTML 路径 (保留 fallback)
    - 5xx/timeout → 重试 3 次后降级 HTML
    - API 成功 → 写入 promotions.raw_data (kind="model_metadata", models=[{model_id, ...}])
    """
    # Phase 2D-2: 总开关（试用阶段可关）
    if not settings.crawl_enabled:
        logger.debug(f"采集已禁用 (AIMC_CRAWL_ENABLED=false), skip: {source.provider}")
        return

    # 2026-11-04: 代码级停用兜底 — 残留 jobstore 任务 / in-flight batch 仍会调到这里
    # (getattr 兜底: 测试/鸭子类型 source 可能没有 enabled 字段, 默认视为启用)
    if not getattr(source, "enabled", True):
        logger.debug(
            f"源已代码级停用 (enabled=False), skip: "
            f"{source.provider}/{source.source_type}"
        )
        return

    # V4.8.3: per-source 禁用检查 (dashboard toggle 写 DB status=disabled)
    try:
        from db.engine import async_session_factory
        from db import crud
        async with async_session_factory() as session:
            db_src = await crud.get_intel_source_by_provider_url(
                session, source.provider, source.url
            )
            if db_src and db_src.status == "disabled":
                logger.debug(
                    f"源已禁用 (dashboard toggle), skip: "
                    f"{source.provider}/{source.source_type}"
                )
                return
    except Exception as e:
        logger.debug(f"per-source 禁用检查失败 (非阻断): {e}")

    # V4.8.3: 自适应降频 — 连续无变化的源降低采集频率
    # consecutive_no_change >= 4 → 4x 间隔 (15min 源 → 1h)
    # consecutive_no_change >= 10 → 8x 间隔 (15min 源 → 2h)
    # 有变化时 differ._update_source_hash 会归零 consecutive_no_change
    try:
        from intelligence.differ import load_no_change_count
        no_change = await load_no_change_count(source)
        if no_change >= 4:
            interval = source.poll_interval or 900
            multiplier = 8 if no_change >= 10 else 4
            effective_interval = interval * multiplier
            from datetime import datetime as _dt
            from db.engine import async_session_factory
            from db import crud
            async with async_session_factory() as session:
                db_src = await crud.get_intel_source_by_provider_url(
                    session, source.provider, source.url
                )
                last_check = db_src.last_check_at if db_src else None
            if last_check and (_dt.now() - last_check).total_seconds() < effective_interval:
                logger.debug(
                    f"自适应降频: {source.provider} 连续 {no_change} 次无变化, "
                    f"距上次检查不足 {effective_interval}s, 跳过"
                )
                return
    except Exception as e:
        logger.debug(f"自适应降频检查失败 (非阻断): {e}")

    try:
        from intelligence.fetcher import fetch_page_with_error
        from intelligence.differ import has_changed
        from intelligence.healer import handle_parse_result, handle_fetch_error
        from intelligence.sources.api_models import fetch_models_via_api, FetchApiError

        content = None
        error = None

        # Phase 3.6: 优先 API 结构化抽取 (如配置了)
        if getattr(source, "api_endpoint", None):
            api_key = await _resolve_api_key(source)
            # V4.8.3: 无可用 API key + 无 HTML fallback → 静默跳过, 不告警
            # 这 7 个 model_list 源 (deepseek/glm/qwen/stepfun/sensenova/hunyuan/moonshot)
            # 配了 api_endpoint 但无对应 channel 的 API key → 每次 401 → 告警刷屏。
            # 配了 key 后自动恢复采集 (api_key 非 None 即走正常流程)。
            if not api_key and not source.url:
                logger.info(
                    f"{source.provider} model_list 源无可用 API key, 静默跳过 "
                    f"(配置 api_key_from='{source.api_key_from}' 对应 channel 后自动恢复)"
                )
                return
            try:
                model_ids = await fetch_models_via_api(
                    base_url=source.api_endpoint,
                    api_key=api_key,
                )
                # 把 model_ids 包装成 model_sync 期望的 raw_data JSON 格式
                # (Phase 3.3 已实现的 process_promotion 消费)
                import json as _json
                models_meta = [
                    {
                        "model_id": mid,
                        "family": source.provider,
                        "source": "api_models",
                        # V4.8.6: 采集来源渠道, 透传到 ModelCapabilitiesLog.provider
                        "source_provider": source.provider,
                        # confidence=1.0 因 API 抽取是 100% 确定性
                        "confidence": 1.0,
                        "confidence_level": "high",
                    }
                    for mid in model_ids
                ]
                content = _json.dumps({
                    "_intelligence_kind": "model_metadata",
                    "provider": source.provider,
                    "models": models_meta,
                }, ensure_ascii=False)
                logger.info(
                    f"API 抽取成功: {source.provider} → {len(model_ids)} 个 model"
                )
                # 模型消失检测 (2026-10-15): 与快照对比, 连续 2 次未出现 →
                # remove_from_group suggestion (人工确认; 防抖=列骤降守卫+连续缺失)
                try:
                    from intelligence.model_absence import detect_missing_models
                    abs_stats = await detect_missing_models(source.provider, model_ids)
                    if abs_stats.get("missing_now"):
                        logger.info(
                            f"[model-absence] {source.provider}: "
                            f"待确认消失 {abs_stats['missing_now']}"
                        )
                except Exception as e:
                    logger.warning(f"模型消失检测失败 (非阻断): {e}")
                # Phase 2a+ fix (2026-08-13): 同时把 model_ids 同步到硅基流动 channel
                # price_snapshots. 让 /v1/models 在重启后立刻可见, 不需要等 router cache
                # 仅硅基流动启用, 其他厂商暂不动 (避免污染)
                if source.provider == "siliconflow":
                    try:
                        from db.engine import async_session_factory
                        from scripts._siliconflow_sync import sync_siliconflow_models_to_price_snapshots
                        async with async_session_factory() as session:
                            added = await sync_siliconflow_models_to_price_snapshots(session, model_ids)
                        if added:
                            logger.info(
                                f"硅基流动 model 列表同步: 新增 {added} 条 price_snapshots"
                            )
                    except Exception as e:
                        logger.warning(f"硅基流动 price_snapshots 同步失败 (非阻断): {e}")
            except FetchApiError as e:
                # 401/403/404 → 不可重试, 降级 HTML
                # 5xx/timeout → 已重试完仍失败, 降级 HTML
                logger.warning(
                    f"API 抽取失败 ({source.provider}, status={e.status_code}): "
                    f"{e} → 降级 HTML 抓取"
                )
                # 让 content/error 走下面 HTML 分支
                error = f"API 失败, 降级 HTML: {e}"

        # HTML 路径 (fallback 或 api_endpoint 未设置)
        # Phase 3.6 增强: 跳过空 url (新厂商 source 只配 api_endpoint 时)
        if content is None and source.url:
            # V6.14 (2026-09-27): 接线 Phase 2B-3 等待策略 — 旧调用只传 url,
            # source.wait_until / wait_for 全项目零消费者 (死配置), SPA 站只能拿到
            # 未水合 SSR 壳 (sensenova /docs 实证: 15.6KB 壳 clean 后 "$/$")
            content, error = await fetch_page_with_error(
                source.url,
                wait_until=getattr(source, "wait_until", None) or "domcontentloaded",
                wait_for=getattr(source, "wait_for", None),
                wait_for_timeout=getattr(source, "wait_for_timeout", None) or 10000,
            )
            if not content:
                logger.warning(f"采集失败: {source.provider} - {error}")
                # 调 handle_fetch_error：累加 error_count + 按规则告警
                await handle_fetch_error(source, error or "未知错误")
                return

            # A-2 (2026-09-08): 内容健康检查 — 错误页不进 differ
            # 错误页字节级稳定 → 入库 last_content 后会永久"无变化"
            # (9/8 实证: 多源错误页导致全系统 14 天零变化检测且无告警)。
            # 走 handle_fetch_error 复用既有 error_count/禁用/恢复机制;
            # API 结构化内容 (JSON) 不检查, 避免误伤小模型列表
            from intelligence.content_guard import classify_content
            healthy, guard_reason = classify_content(content)
            if not healthy:
                logger.warning(
                    f"内容健康检查不通过: {source.provider} - {guard_reason}"
                )
                await handle_fetch_error(
                    source, f"{guard_reason} (head={content[:150]!r})"
                )
                return
        elif content is None:
            # api_endpoint 失败且没配 HTML url (新厂商 source 常见)
            logger.warning(
                f"采集失败: {source.provider} - API 失败且无 HTML url 配置, "
                f"已跳过本次采集"
            )
            await handle_fetch_error(source, "API 失败且无 HTML url 配置")
            return

        # 2. Diff 检测
        # V6.5 S4 (production-review): peek/commit 两段式 — 旧实现先落 hash
        # 再解析, 解析失败(LLM 超时/异常/无规则)即把该次变化永久吞掉(页面
        # 字节不再变则永不重试)。peek 判定, 解析成功才提交 hash。
        changed = await has_changed(source, content, commit=False)
        if not changed:
            logger.debug(f"无变化，跳过: {source.provider}")
            return

        logger.info(f"检测到变化: {source.provider} -> 触发自愈流程")

        # 3. 自愈流程（AI 解析 → CSS 降级 → 告警）
        # Phase 2B-2: handle_parse_result 接收原始 content，自己跑 AI
        # V6.5 S4: 返回 True(AI/CSS 任一入库成功)才提交新 hash; False 保留
        # 旧 hash, 下轮同内容重新判定"有变化"自动重试
        from intelligence.differ import commit_source_hash
        parsed_ok = await handle_parse_result(content, source)
        if parsed_ok:
            await commit_source_hash(source, content)
        else:
            # V6.23: 解析失败护栏 — 同一变化连续失败 N 次自动放弃 (提交 hash)
            # 背景: 动态页 (如 stepfun news) hash 每次抓取都不同, 但 AI 持续
            # 提取不出优惠 → "保留旧 hash 下轮重试" 变成每小时无限重试, 白烧
            # 解析调用且 last_check_at 永远不更新 (盲区审计误判源失联)。
            # 到阈值后提交 hash 放弃该次变化: 放弃的是"这一版页面", 页面真出
            # 新内容时 hash 又会变 → 重新触发解析, 不吞真实变化。
            from intelligence.differ import _increment_parse_fail, reset_parse_fail_count
            fail_count = await _increment_parse_fail(source)
            threshold = settings.parse_fail_abandon_threshold
            if fail_count >= threshold:
                logger.warning(
                    f"解析连续失败 {fail_count} 次 ≥ {threshold}, 放弃该变化并提交 hash: "
                    f"{source.provider}"
                )
                await commit_source_hash(source, content)
                await reset_parse_fail_count(source)
            else:
                logger.warning(
                    f"解析失败 ({fail_count}/{threshold}), 保留旧 hash 下轮重试: "
                    f"{source.provider}"
                )

    except Exception as e:
        # 外层 Exception 是代码 bug，开发者排查用
        # 不发 Telegram 避免刷屏（设计选择）
        logger.error(f"采集任务异常: {source.provider} - {e}", exc_info=True)


async def _resolve_api_key(source) -> Optional[str]:
    """从渠道/账号读 api_key (解密), 给 api_endpoint 鉴权用

    Phase 3.6: 优先用 source.api_key_from 对应 provider 的 active channel 的 api_key
    - 如果 provider 没 channel → 返回 None (按公开 endpoint 走)
    - API-Sec-1: api_key 在 DB 加密存储, 通过 try_decrypt 拿明文

    2026-09-09: V4.8 多账号迁移后 key 实际存 accounts 表 (生产 channels 表无
    key 列, 渠道级读取恒空 → 7 个 API 型 model_list 源恒静默跳过, 24h ~342 次)。
    渠道无 key 时回退该渠道第一个 active 账号, 解密路径与
    gateway.router._resolve_account_key 一致。
    """
    if not getattr(source, "api_key_from", None):
        return None

    try:
        from db.engine import async_session_factory
        from db.crud import list_active_channels_by_provider, get_accounts_by_channel
        from security.crypto import try_decrypt

        provider = source.api_key_from
        async with async_session_factory() as session:
            channels = await list_active_channels_by_provider(session, provider)

        if not channels:
            logger.debug(f"{provider} 无 active channel, 走公开 endpoint")
            return None

        # 取第一个 active channel (通常个人用只有 1 个)
        ch = channels[0]
        ciphertext = getattr(ch, "api_key_ciphertext", None)
        if ciphertext:
            plaintext = try_decrypt(ciphertext, settings.aimc_master_key)
            if plaintext:
                return plaintext

        # 渠道级无 key → 回退该渠道第一个 active 账号 (key 实际存放处)
        async with async_session_factory() as session:
            accounts = await get_accounts_by_channel(session, ch.id)
        for acc in accounts:
            if getattr(acc, "status", None) != "active":
                continue
            if acc.api_key_ciphertext is not None:
                plaintext = try_decrypt(acc.api_key_ciphertext, settings.aimc_master_key)
                if plaintext:
                    return plaintext
            if acc.api_key:
                # 明文 (deprecated, 仅迁移期老库)
                return acc.api_key

        logger.debug(f"{provider} 渠道与账号均无可用 key, 走公开 endpoint")
        return None
    except Exception as e:
        logger.warning(f"读取 {source.api_key_from} api_key 失败: {e}, 走公开 endpoint")
        return None


async def _refresh_route_cache():
    """定时刷新路由缓存"""
    try:
        from gateway.router import route_engine
        await route_engine.refresh_cache()
    except Exception as e:
        logger.error(f"路由缓存刷新失败: {e}")


async def _check_key_rotation_task():
    """API-Sec-3: 每天扫一次 key 轮换 (30 天阈值), 飞书告警超期 key"""
    try:
        from scripts.check_key_rotation import check_key_rotation
        count = await check_key_rotation()
        logger.info(f"key 轮换检查完成: {count} 个告警")
    except Exception as e:
        logger.error(f"key 轮换检查失败: {e}", exc_info=True)


async def _cross_source_detection_task():
    """Phase 4 E3: 每天 1 次跨源交叉验证，检测后入库到 cross_source_discrepancies"""
    try:
        from intelligence.cross_source_validator import detect_and_record
        summary = await detect_and_record()
        logger.info(
            f"跨源验证完成: models={summary['total_models']} "
            f"分歧={summary['with_discrepancy']} 入库={summary['recorded']}"
        )
    except Exception as e:
        logger.error(f"跨源验证失败: {e}", exc_info=True)


async def _monthly_official_audit_task():
    """Phase 4 v4.3.1 (2026-08-13): 月度官方源审查

    爬 5 家厂商官方 API 文档 (DeepSeek/Kimi/MiniMax/Qwen/GLM),
    跟 model_registry model_id 集合 diff,
    发现漂移 → Bark/Server酱/Feishu 告警.

    复用 scripts/check_model_consistency.check_official_consistency
    """
    try:
        from db.engine import async_session_factory
        from scripts.check_model_consistency import check_official_consistency

        async with async_session_factory() as session:
            diffs = await check_official_consistency(session)

        # 统计漂移
        official_only_total = sum(len(d.official_only) for d in diffs)
        registry_only_total = sum(len(d.registry_only) for d in diffs)
        fetch_errors = sum(1 for d in diffs if d.fetch_error)

        logger.info(
            f"月度官方源审查完成: 官方漂移 {official_only_total} 个, "
            f"registry 漂移 {registry_only_total} 个, 爬取失败 {fetch_errors} 个"
        )

        # 有漂移或爬取失败 → 告警
        if official_only_total > 0 or registry_only_total > 0 or fetch_errors > 0:
            try:
                from intelligence.alerter import send_alert
                msg = (
                    f"月度官方源审查发现漂移:\n"
                    f"- 官方有 / registry 无: {official_only_total} 个 model\n"
                    f"- registry 有 / 官方无: {registry_only_total} 个 model\n"
                    f"- 爬取失败: {fetch_errors} 个厂商\n"
                    f"建议: 跑 python scripts/check_model_consistency.py --check official 查看详情"
                )
                await send_alert(
                    msg,
                    key="monthly_audit:official_source_drift",
                    silence_seconds=86400,
                )
            except Exception as e:
                logger.warning(f"月度审查告警发送失败 (非阻断): {e}")
    except Exception as e:
        logger.error(f"月度官方源审查失败: {e}", exc_info=True)


async def _weekly_suggest_changes_task():
    """方案A (2026-08-14): 每周一 09:00 跑 suggest_changes

    流程:
    1. 跑 intelligence/analytics/suggest_changes.py (默认 shadow mode 写 log)
    2. 写入 db (status=pending) 等 dashboard review
    3. 周报 09:00 拉取 pending/approved 建议, 推到 Bark/Feishu

    设计:
    - 跟周报生成同时间 (周一 09:00) 保证建议能在周报里看到
    - shadow mode 默认开: 不写 db, 只写 auto_apply_shadow.log (为远期自动应用积累数据)
    - 半年后看 shadow log 跟人工批准的一致率, 决定是否开真自动应用

    失败模式:
    - 最小数据门槛不满足 (usage_logs < 30) → 跳过, 不报错
    - 数据源 query 失败 → log error, 下周重试
    """
    try:
        # 用 subprocess 跑 (跟 scripts/ 风格一致, 不在 scheduler 进程内)
        import subprocess
        import sys as _sys
        result = subprocess.run(
            [_sys.executable, "-m", "intelligence.analytics.suggest_changes",
             "--apply"],  # 生产模式: 写 db (周报需要读)
            cwd=_PROJECT_ROOT,  # V6.5: 相对模块定位 (原硬编码 /home/lxc/aimc, 换部署路径即静默断)
            capture_output=True,
            text=True,
            timeout=120,
        )
        if result.returncode == 0:
            logger.info("方案A: 周建议生成完成 (--apply)")
            # 提取建议数 (从 stdout 找 "总计: X model + Y group")
            for line in result.stdout.splitlines():
                if "总计:" in line:
                    logger.info(f"  {line.strip()}")
                    break
        else:
            logger.error(f"方案A: 周建议生成失败 (rc={result.returncode})")
            logger.error(f"  stdout: {result.stdout[-500:]}")
            logger.error(f"  stderr: {result.stderr[-500:]}")
    except subprocess.TimeoutExpired:
        logger.error("方案A: 周建议生成超时 (>120s)")
    except Exception as e:
        logger.error(f"方案A: 周建议生成异常: {e}", exc_info=True)


async def _weekly_usage_feedback_task():
    """评测 P3 (2026-12-04): 每周一 09:10 跑使用数据回流修正

    产出 ModelChangeSuggestion (based_on.source=usage_feedback), 复用建议中心
    审批 + apply_suggestions 应用。规则与阈值见 evaluation/usage_feedback.py。
    """
    try:
        import subprocess
        import sys as _sys
        result = subprocess.run(
            [_sys.executable, "-m", "evaluation.usage_feedback", "--apply"],
            cwd=_PROJECT_ROOT,
            capture_output=True,
            text=True,
            timeout=180,
        )
        if result.returncode == 0:
            logger.info("评测P3: 用量回流建议生成完成 (--apply)")
            for line in result.stdout.splitlines():
                if "无使用数据回流建议" in line or "->" in line:
                    logger.info(f"  {line.strip()}")
        else:
            logger.error(f"评测P3: 用量回流建议生成失败 (rc={result.returncode})")
            logger.error(f"  stderr: {result.stderr[-500:]}")
    except subprocess.TimeoutExpired:
        logger.error("评测P3: 用量回流建议生成超时 (>180s)")
    except Exception as e:
        logger.error(f"评测P3: 用量回流建议生成异常: {e}", exc_info=True)


# A-2 (2026-09-08): 盲区判定阈值 — 全部在采HTML源距最后变化检测超过此天数 → 失明
# 依据: 官网优惠月级变化是常态, 单源 7 天无变化不告警 (进周报);
#       但全部源 7 天零变化 = 系统级失明 (9/8 实证: 14 天零变化无人知晓)
BLINDSPOT_DAYS = 7
# 参与盲区判定的最小在采源数 (避免样本过小时误报)
BLINDSPOT_MIN_SOURCES = 3
# "在采" 判定: 距上次检查在此窗口内 (说明爬虫还活着, 而不是停摆)
BLINDSPOT_ACTIVE_WINDOW_HOURS = 48
# 2026-11-04: 长间隔采集 job 在重启时保留原 next_run_time 的门槛 (秒)
# 低于该值顺延无害; 高于该值不保留就会被"每次重启 +1 周期"无限推迟
PRESERVE_NEXT_RUN_MIN_INTERVAL = 604800  # 7 天


async def _audit_source_structure() -> None:
    """轴3 (2026-11-04): 盲区审计扩展 — 结构性死源 + 重复源判定。

    11-04 盘点实证: qwen/hunyuan/moonshot model_list 三个 active 源从未成功
    执行过 (配了 api_key_from 但对应渠道不存在 → _resolve_api_key None →
    每轮静默跳过), 旧盲区判据 (参与源 7 天零变化) 结构性抓不到这类死亡。
    - Rule A: active 源 last_check_at IS NULL (从未执行) → 结构性死源告警;
    - Rule B: 同 (provider, source_type) 多行 active → 重复源告警。
    注: "last_check >48h" 不进判定 — 自适应降频 (no_change≥4 → 4×/8× 间隔)
    是健康态, 8 天一查的 deepseek model_list 会被误报。
    """
    from sqlalchemy import select

    from db.engine import async_session_factory
    from db.models import IntelSource

    async with async_session_factory() as session:
        rows = (await session.execute(
            select(IntelSource).where(IntelSource.status == "active")
        )).scalars().all()

    # Rule C/D 需要全量行 (含 disabled/error) — 走 crud helper 取, 不动上面的
    # active 查询 (Mimosa 对含 select 的 hunk 误报, 家规: hunk 避开)
    from db import crud as _crud

    async with async_session_factory() as session:
        rows_all = list(rows)
        for _status in ("disabled", "error"):
            rows_all.extend(
                await _crud.get_intel_sources(session, status=_status)
            )

    never_ran = [r for r in rows if r.last_check_at is None]
    if never_ran:
        detail = "\n".join(
            f"- {r.provider}/{r.source_type} (id={r.id})" for r in never_ran)
        logger.warning(
            f"[盲区审计] {len(never_ran)} 个 active 源从未执行 (结构性死源): "
            + ", ".join(f"{r.provider}/{r.source_type}" for r in never_ran)
        )
        from intelligence.alerter import send_alert
        await send_alert(
            f"⚠️ 盲区审计: {len(never_ran)} 个 active 源从未执行 (结构性死源, "
            f"典型=配置了 api_key_from 但渠道不存在, 每轮静默跳过):\n{detail}\n"
            f"处置: 配渠道/补 key, 或把源置 disabled 显性化",
            key="blindspot_audit:never_ran",
            silence_seconds=24 * 3600,
        )

    seen = {}
    dupes = []
    for r in rows:
        key = (r.provider, r.source_type)
        if key in seen:
            dupes.append((seen[key], r))
        else:
            seen[key] = r
    if dupes:
        detail = "\n".join(
            f"- {a.provider}/{a.source_type}: id={a.id} 与 id={b.id}"
            for a, b in dupes)
        logger.warning(
            f"[盲区审计] {len(dupes)} 组重复 active 源: {detail}")
        from intelligence.alerter import send_alert
        await send_alert(
            f"⚠️ 盲区审计: {len(dupes)} 组重复 active 源 (同 provider+type 多行):\n{detail}\n"
            f"处置: 保留正常行, 删/禁另一行",
            key="blindspot_audit:duplicate_sources",
            silence_seconds=7 * 86400,
        )

    # === Rule C (2026-11-04): 已启用但从未落过状态行 ===
    # 成功/失败两条路径都会 upsert intel_sources (differ / handle_fetch_error),
    # 所以"DB 里没有对应行"只有一个解释: 该源从未真正执行过。
    # 旧 Rule A 只扫 status=active 的行 → 这类完全无行的源天然是盲区
    # (实证: artificial_analysis / opencompass 自 V4.8.3 注册起从未执行)。
    from intelligence.sources import get_all_sources

    mem_sources = [
        s for s in get_all_sources()
        if getattr(s, "enabled", True)
    ]
    db_keys = {(r.provider, r.url) for r in rows_all}
    never_rowed = [
        s for s in mem_sources if (s.provider, s.url) not in db_keys
    ]
    if never_rowed:
        detail = "\n".join(
            f"- {s.provider}/{s.source_type} (url={s.url or '(API only)'})"
            for s in never_rowed)
        logger.warning(
            f"[盲区审计] {len(never_rowed)} 个启用源从未落过状态行: "
            + ", ".join(f"{s.provider}/{s.source_type}" for s in never_rowed)
        )
        from intelligence.alerter import send_alert
        await send_alert(
            f"⚠️ 盲区审计: {len(never_rowed)} 个启用源从未成功执行过 "
            f"(库里无任何状态行, 典型=周级 job 被重启无限推迟 / 缺 key 静默跳过):\n"
            f"{detail}\n处置: 手动采集一次确认链路, 或代码级停用显性化",
            key="blindspot_audit:never_rowed",
            silence_seconds=7 * 86400,
        )

    # === Rule D (2026-11-04): 孤儿行 (DB 有行 / 内存无源) ===
    # 状态键是 (provider, url): 源 URL 改过之后旧行留在库里, 采集管理页只渲染
    # 内存源 → 既不可见也不可管 (实证: 7 条 qwen/deepseek/hunyuan/sensenova 旧 URL
    # 行躺了三周)。这里只告警, 不自动删 (留着可查历史 last_check)。
    mem_keys = {(s.provider, s.url) for s in get_all_sources()}
    orphans = [r for r in rows_all if (r.provider, r.url) not in mem_keys]
    if orphans:
        detail = "\n".join(
            f"- id={r.id} {r.provider}/{r.source_type} status={r.status} url={r.url}"
            for r in orphans)
        logger.warning(f"[盲区审计] {len(orphans)} 条孤儿 intel_sources 行")
        from intelligence.alerter import send_alert
        await send_alert(
            f"⚠️ 盲区审计: {len(orphans)} 条孤儿采集源行 (DB 有, 代码里已无此源; "
            f"采集管理页看不到也管不到):\n{detail}\n"
            f"处置: 确认无用后 DELETE FROM intel_sources WHERE id IN (...)",
            key="blindspot_audit:orphan_sources",
            silence_seconds=7 * 86400,
        )


async def intel_blindspot_audit_task():
    """A-2 (2026-09-08): 系统级盲区审计 — 每 6h 检查"情报系统是否失明"

    故障模式: 每个源局部都"正常" (采集成功 + 无变化), 但全局已失明 —
    9/8 实证: 错误页字节级稳定 → differ 判无变化 → 14 天全系统零变化检测,
    全程无告警。本任务是最后一道防线: 站在全局视角看"系统多久没产出过变化了"。

    判据 (三者同时满足才告警, throttle 3 天):
    1. 参与 HTML 采集的 active 源 (web_page/announcement/price_aggregator) 数量
       >= BLINDSPOT_MIN_SOURCES — 排除 model_list (缺 key 空转) / benchmark (周级) /
       从未检查过的源
    2. 全部参与源 last_check_at 距今 < 48h — 爬虫还在正常跑
    3. 全部参与源 last_changed_at 距今 > BLINDSPOT_DAYS 天 — 但很久没见到任何变化

    轴3 (2026-11-04) 扩展两条独立判定 (_audit_source_structure):
    - Rule A 结构性死源: active 源 last_check_at 为 NULL (从未执行, 典型=
      配了 api_key_from 但渠道不存在 → 每轮静默跳过) — 11-04 盘点实证
      qwen/hunyuan/moonshot model_list 三源从未跑过而旧判据全没抓;
    - Rule B 重复源: 同 (provider, source_type) 多行 active
      (minimax model_list 曾 api:// 死约定行 + 正常行双 active)。
    注: "active 源 >48h 未检查" 不进判定 — 自适应降频 (no_change≥4 → 4×/8×
    间隔) 是健康态, 8 天一查的 deepseek model_list 会被误报。
    """
    try:
        from datetime import timedelta

        from sqlalchemy import select

        from db.engine import async_session_factory
        from db.models import IntelSource

        now = datetime.now()
        # --- 轴3 (2026-11-04): 结构性死源 + 重复源判定 (独立于旧判据链) ---
        await _audit_source_structure()

        participating_types = ("web_page", "announcement", "price_aggregator")
        async with async_session_factory() as session:
            rows = (
                await session.execute(
                    select(IntelSource).where(
                        IntelSource.status == "active",
                        IntelSource.source_type.in_(participating_types),
                    )
                )
            ).scalars().all()

        running = []
        for r in rows:
            if r.last_check_at is None:
                continue  # 从未检查过 (新源/空转源), 不参与判定
            age_hours = (now - r.last_check_at).total_seconds() / 3600
            if age_hours > BLINDSPOT_ACTIVE_WINDOW_HOURS:
                continue  # 长期未检查 (爬虫没跑它), 不参与判定
            running.append(r)

        if len(running) < BLINDSPOT_MIN_SOURCES:
            logger.debug(
                f"盲区审计: 在采源不足 {BLINDSPOT_MIN_SOURCES} 个"
                f" (实际 {len(running)}), 跳过判定"
            )
            return

        changed_since = now - timedelta(days=BLINDSPOT_DAYS)
        stale = [r for r in running if not r.last_changed_at or r.last_changed_at < changed_since]
        if len(stale) < len(running):
            logger.debug(
                f"盲区审计: {len(running)} 个在采源中 {len(running) - len(stale)} 个"
                f"近 {BLINDSPOT_DAYS} 天有变化, 系统健康"
            )
            return

        lines = [f"⚠️ 情报系统疑似失明: {len(running)} 个在采源已 {BLINDSPOT_DAYS} 天零变化检测"]
        for r in running:
            days_stale = (
                (now - r.last_changed_at).days if r.last_changed_at else "从未"
            )
            lines.append(
                f"- {r.provider}/{r.source_type}: 连续无变化 {r.consecutive_no_change} 次, "
                f"最后变化 {days_stale} 天前, url={r.url}"
            )
        lines.append("建议: 检查采集源是否抓到错误页 (content_guard 告警) / 页面改版 / 反爬")
        from intelligence.alerter import send_alert
        await send_alert(
            "\n".join(lines),
            key="blindspot_audit:intel_blind",
            silence_seconds=3 * 86400,
        )
        logger.warning(lines[0])
    except Exception as e:
        logger.error(f"盲区审计失败: {e}", exc_info=True)
