# 调度 / 运维入口 / 架构收口 评估（2027-01-01，讨论稿）

> 背景：项目定时任务增多、补丁层叠。用户问：是否需要统一调度总线 / 统一运维入口？
> 架构是否该重构？结论先给：**不新建调度器、不整体重构；先做「统一运维入口 + 调度注册表」（薄层），
> 再做 dashboard/routes 拆分等结构性收口**。

## 1. 现状盘点（生产 tx-ai，2027-01-01）

### 1.1 进程内 APScheduler（`data/scheduler_jobs.db`，启动注册 38 个，jobstore 41 条）

| 类别 | 数量 | 例子 |
|---|---|---|
| 情报采集 batch | 26 | `batch_crawl_<provider>_<interval>`（deepseek 4 / glm 3 / qwen 3 / sensenova 2 / minimax 2 / stepfun 2 / siliconflow 2 / hunyuan 2 / moonshot 2 / kimi 1 / openrouter 1 / qianwenai 1 / free_llm_collection 1） |
| 网关/配额维护 | 6 | `refresh_route_cache`、`channel_health_probe`、`quota_recovery_probe`、`cooldown_cleanup`、`check_key_rotation`、`balance_sync` |
| 情报维护 | 6 | `cross_source_detection`、`intel_blindspot_audit`、`monthly_official_audit`、`promotion_cleanup`、`account_health_log_cleanup`、`transcript_log_cleanup` |
| 建议/告警 | 3 | `weekly_suggest_changes`、`weekly_usage_feedback`、`v44_alerts_check` |

（合计 26 + 15 = 41；jobstore 与 `job_health` 各 41 条、id 完全一致。）

- 注册：`intelligence/scheduler.py::start_scheduler()`（~300 行，17 段 `scheduler.add_job(...)` 命令式注册）；
  间隔来自 `intel_sources.poll_interval`（DB）或 `DEFAULT_POLL_INTERVALS`（代码）。
- 健康：APScheduler event listener → `record_job_health_event` → `job_health` 表（41 行）；
  `GET /api/jobs/health`（周期感知健康分级）+ 看板运维页「调度任务健康卡」。
- 韧性：watchdog（300s 巡检 / 600s 滞后重排 + 告警）、长间隔 job 不重锚、`_prune_stale_crawl_jobs`、
  自适应降频、独立 jobstore（2026-10-01 锁库事故后已修）。

### 1.2 进程外 systemd timer（3 个 AIMC 专属）

| unit | 时间 | 作用 |
|---|---|---|
| `aimc-backup.timer` | 每日 03:30 | DB 备份 → quick_check → gzip → COS `aimc-bp/`（14 天）→ 本地留 2 份 → 心跳 |
| `aimc-ops-guard.timer` | 每日 09:00 | 月流量 ≥70% / 磁盘 ≥80% / 备份心跳 >48h 告警 |
| `aimc-weekly-report-system.timer` | 周一 09:00 | 周报生成 + 飞书推送 |

（crontab 只有云厂商 stargate；KO 的 3 个 timer 属另一项目。）

### 1.3 触发与可观测入口（散）

- 手动触发：`POST /api/sources/run-now`（仅 intel 源）、`systemctl start aimc-backup.service`、
  `python scripts/generate_weekly_report.py`、`python scripts/manual_import.py` …
- 状态：`/api/jobs/health`（仅进程内）、`systemctl list-timers`（外部 3 个）、
  `/opt/aimc/backups/.last_backup_ok` 文件、COS 列表（`cos_backup.py ls`）。
- 看板运维页 9 个 loader / 15+ 端点；CLI `scripts/aimc.py` 9 类命令（status/models/auth/accounts/keys/usage/
  suggestions/cooldown/cache）—— 不含 jobs / 备份 / COS。

## 2. 问题诊断（"叠床架屋"在调度/运维面的表现）

| # | 问题 | 证据 |
|---|---|---|
| P1 | **两个调度平面**没有统一视图/触发/健康：进程内 41 个 vs systemd 3 个，看板只看得到前者 | `/api/jobs/health` 只读 `job_health`；`systemctl list-timers` 另看 |
| P2 | **注册是命令式大函数**：加任务=改 `start_scheduler()`；条件注册；job_id 规则散落（`batch_crawl_*` 后缀即间隔） | scheduler.py 273-575 |
| P3 | **健康/告警机制多套**：job_health listener、watchdog、盲区审计 Rule A/B/C/D、ops_guard、备份心跳、周报 timer | 各自独立，无统一"系统是否健康"判据 |
| P4 | **运维入口散**：看板 15+ 端点 + CLI 9 类 + 若干脚本；无「系统总览」单端点；备份/COS 不在 API/CLI | 见 §1.3 |
| P5 | **配置三平面**：`Settings` 69 个字段（.env）+ `settings_runtime`（DB，生产 2 键）+ 模块硬编码常量 | config.py / settings_runtime / 各模块 |

## 3. 建议方案（先薄后厚，不新建调度器）

### A. 统一运维入口（先做，1–2 天，低风险）

- `GET /api/ops/status` — 单端点系统总览：版本/commit、scheduler 存活 + job 健康计数（healthy/warning/stale/unknown）、
  外部 timer 状态（last/next/active，读 systemd）、备份（本地最新 + COS 最新 + 心跳 + COS 用量）、
  cooldown/pending 计数、情报源摘要、配置漂移提示。
- `GET /api/ops/jobs` — 统一任务清单：进程内（来自注册表 + job_health）+ 外部 3 个 timer（metadata 条目），
  字段 `job_id / plane(process|systemd) / schedule / last_run / last_success / next_run / health / last_error / runnable`。
- `POST /api/ops/jobs/{id}/run` — 进程内：立即执行（一次性 `add_job(next_run_time=now)` 或直接跑协程）；
  外部：`systemctl start <unit>`（需 sudoers 白名单 3 个 unit，或不做触发只读）。
- `GET /api/ops/backups` — 本地备份列表 + COS 列表（复用 `scripts/cos_backup.py ls`）+ 心跳。
- CLI：`scripts/aimc.py ops status|jobs|run <id>|backups`。
- 看板：运维页顶部「系统总览」卡（单端点渲染，替代 3 处拼凑）。

### B. 调度注册表（薄层，1 天，接在 A 之后）

- **不新建调度总线**：APScheduler 已是总线（持久 jobstore + listener + watchdog，10-01 事故后已验证）。
  缺的是**声明式注册表**与**外部任务入册**。
- 新增 `intelligence/job_registry.py`：`JOBS = [JobSpec(id, func, trigger, name, tags, timeout, external=None)]`；
  `start_scheduler()` 改为遍历注册表注册（batch_crawl 由 sources 生成 spec）；3 个 systemd timer 以
  `external={"unit": "aimc-backup.timer", "runner": "systemd"}` 条目入同一清单。
- 健康统一：进程内继续 `record_job_health_event`；外部条目由 ops 层读 systemd 状态 + 心跳文件映射到同一 `health` 字段。
- 收益：加任务=加一条 spec；`/api/ops/jobs` 天然统一；job_id 规则收进注册表。

### C. 架构收口（不做整体重构；按性价比排序，各 0.5–2 天）

| 优先级 | 事项 | 说明 |
|---|---|---|
| 1 | `dashboard/routes.py`（4891 行）按域拆 router：channels/accounts、usage/cost、suggestions、sources/intel、eval、ops | 纯搬迁，现有端点测试兜底；单文件最大可维护性风险 |
| 2 | `gateway/proxy.py` 渠道特判清洗器（`sanitize_tool_history` / `sanitize_message_reasoning` / `requires_reasoning_echo` / `drop_params`）→ 数据驱动「channel quirks」注册表 | 每加一个渠道怪癖就打一次补丁；收敛成表 |
| 3 | 配置收敛：明确 `Settings(.env) > settings_runtime(DB) > 默认` 优先级并文档化；定时周期统一走注册表/DB | 69 字段 + 2 runtime 键 + 硬编码常量 |
| — | 明确不做：微服务化 / 消息队列 / 独立调度服务 / 整体重写 | 核心（router/proxy/db）稳定、1369 测试兜底，重写风险远大于收益 |

## 4. 建议顺序

1. **统一运维入口（A）** + 顺手把 3 个 systemd timer 纳入只读视图 —— 立刻解决"哪里看/怎么跑"；
2. **调度注册表（B）** —— 让 A 的清单成为唯一事实源；
3. `dashboard/routes.py` 拆分（C1）；
4. channel quirks 收敛（C2）与配置收敛（C3）按需。

## 5. 待拍板

- 是否同意「不新建调度总线，做注册表 + 统一运维入口」这一方向？
- 外部 systemd timer 是否允许从看板/API 触发（需要给 `aimc` 用户 3 个 unit 的 sudo 白名单），还是只读展示？
- 先做 A（运维入口）还是 A+B 一起？
