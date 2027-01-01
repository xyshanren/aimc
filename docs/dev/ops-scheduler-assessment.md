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

## 5. 已拍板（2027-01-01 第二轮）

- 同意「**不新建调度总线，做注册表 + 统一运维入口**」；
- 3 个 systemd timer **只读展示**（保持 systemd 定时触发，不给触发 API）；
- 实施顺序 **A → B → C**。

## 6. 第二轮补充发现（2027-01-01）

### 6.1 优惠审查两条重复（已修复）

- **现象**：`promotion_review_queue` 两条 pending，同 url `https://www.sensenova.cn/token-plan`、
  同 provider `sensenova`，标题措辞不同（"…套餐订阅" / "…订阅套餐"），created 20:43 / 21:46。
- **根因**：`healer._alert_low_confidence` 去重键是 `(provider, title, approved=0, 24h)` —— AI 每次解析
  标题措辞会变，同页面被重复入队；url 未参与匹配。
- **修复**：去重条件加 `or_(title == ..., url == ...)`（url 稳定，同 url 的 pending 只留一条）；
  测试 `tests/test_promotion_review_dedup.py`。生产重复行 id=14 已标 `rejected`（保留审计），id=15 保留待审。

### 6.2 待审 / 观察类功能是否整合

现有四个卡片分属三页、数据源与审批语义各不相同：

| 卡片 | 位置 | 数据源 | 性质 |
|---|---|---|---|
| 待确认能力变更 | 情报页 `/api/pending-review` | `model_capabilities_log` approved=0 | 待审（有 approve/reject） |
| 优惠审查 | 情报页 `/api/promotion-reviews` | `promotion_review_queue` approved=0 | 待审（有 approve/reject） |
| 发现但不可路由 | 情报页（前端拼 3 个端点） | registry + prices + groups 合成 | 只读观察 |
| 自动入组观察 | 运维页 `/api/ops/auto-join-metrics` | 自动入组统计 | 只读观察 |
| 使用数据回流修正 | 评测页 `/api/eval/usage-suggestions` | 已写 `model_change_suggestions`（origin=usage_feedback） | 待审（已进建议中心）+ 生成触发器 |

建议按「**待审类 → 建议中心；观察类 → 系统总览**」整合（纳入 C 序列）：

1. **待审类并入统一建议中心**（`/api/suggestions/unified` 现有 model/group/price 三源，扩为五源）：
   - `promotion`（`promotion_review_queue` approved=0）→ 批准/拒绝沿用现有语义（approve 写 promotions）
   - `capability`（`model_capabilities_log` approved=0）→ 批准/拒绝沿用现有语义
   - 看板「建议中心」卡与顶栏 badge 自然覆盖；情报页原卡片可保留为筛选视图或撤掉
2. **只读观察类归入统一运维入口**（A 的 `/api/ops/status` 或 `/api/ops/observations`）：
   发现但不可路由（服务端算好，替代前端 3 端点合成）→ 运维页「系统总览」区块；
   **自动入组观察**见 §6.3（建议撤卡，只在总览留一个数字）；情报页/评测页保留跳转。
3. **使用数据回流修正**：列表已进建议中心（origin=usage_feedback），评测页卡片保留「生成建议」按钮即可
   （或改为跳转建议中心）。

修订后的 C 序列：C1 `dashboard/routes.py` 拆分 → C2 待审源统一（promotion/capability 进 unified）→
C3 channel quirks 收敛 → C4 配置收敛 → C5 观察卡归入运维总览（可随 A 一起做）。

### 6.3 自动入组观察：已完成使命，建议撤卡

- 出身：V6.3 F3（2026-09-05）埋点，5 组指标服务 `AUTO_JOIN_NON_T0` 决策（S1–S4）。
  **决策已于 2026-09-11 落定**（V6.4 S3：`AUTO_JOIN_NON_T0=True` + `AUTO_JOIN_MIN_CONFIDENCE=0.9`）→ 使命完成。
- 生产数据（2027-01-01 查）：`model_capabilities_log` 的 `ai_infer` 行 **pending=0**；最近一条 `ai_infer`
  记录 2026-12-05（create/tier -1），此前 2026-11-02（metadata -1）；近 30 天全表仅 9 行（多为 manual）。
  2026-10-12 起 Playwright 促销采集源已停用，intel_auto 的 `ai_infer` 产出基本停止。
- 建议：**撤掉运维页「自动入组观察」卡**（数据全零、无决策用途）；`GET /api/ops/auto-join-metrics`
  端点保留（向后兼容/脚本）；在 `/api/ops/status` 留一个 `pending_ai_infer` 计数（当前 0）。
  若将来重新启用 intel 采集、需要再看自动入组效果，可从端点直接恢复卡片。

### 6.4 周报：归入运维总览（只做状态条目，不动周报查看页）

- 现状：`aimc-weekly-report-system.timer`（周一 09:00）→ `scripts/generate_weekly_report.py`
  聚合 + 生成 → `/opt/aimc/reports/weekly_<date>.md` + `weekly-latest.md` → `publish_report.py` 推送（best-effort）。
  看板在**情报页**有周报查看（`/api/reports`、`/api/reports/latest`）。
- **建议**：运维总览加一个「周报」状态条目（不是搬查看页）：最近一期文件/生成时间、timer 下次触发、
  **推送状态**（成功/失败/原因），并给跳转链接到现有周报查看页；`/api/ops/jobs` 里把周报 timer 作为外部任务展示。
- **顺带发现（已存在，非本次引入）**：飞书周报推送自 **2026-11-01 起连续失败** 10 次，
  错误 `code=19022 "Ip Not Allowed"`（机器人 IP 白名单未放行 tx-ai 出口 IP）；周报文件仍正常落盘
  （`weekly_2026-12-21.md` 等），只是推送静默失败（best-effort 忽略退出码）。运维总览的「推送状态」
  正好能把这种静默失败暴露出来；修复需在飞书机器人后台加 IP 白名单（或换推送渠道），属运维动作。

## 7. 实施记录（2027-01-01，Phase A 已落地）

- `dashboard/ops.py`（新）：`GET /api/ops/status`（单端点总览）、`GET /api/ops/jobs`（进程内 + 3 个
  systemd timer 只读）、`GET /api/ops/backups`（本地 + COS 列表）、`POST /api/ops/jobs/{id}/run`（仅进程内，
  外部 timer 400）；`gateway/app.py` 注册。DB 读用同步 `Session.query`（与 `db/job_health_ops.py` 同口径）。
- `db/job_health_ops.py`：抽 `interval_for_job` / `classify_health`（`/api/jobs/health` 与 ops 总览同口径）。
- `scripts/publish_report.py`：推送后写 `reports/.last_publish.json`（at/channel/ok/report），总览「周报」条目读它。
- 看板：运维页顶部新增「系统总览」卡（`loadOpsOverview`）；撤「自动入组观察」卡（端点保留，总览里
  `pending_ai_infer` 计数）；`/api/ops/jobs` 外部 timer 只读展示。
- CLI：`scripts/aimc.py ops status|jobs|backups|run <job_id>`。
- 测试：`tests/test_ops_entry.py` 8 项。
- 下一步：B（调度注册表 `intelligence/job_registry.py` + start_scheduler 遍历注册表 + 外部 timer 入册）。

### 7.1 Phase B（2027-01-01 同日）：调度注册表

- `intelligence/job_registry.py`（新）：`JobSpec`（id/name/func/trigger_factory/next_run_now/external/tags）
  + `core_specs()`（15 条进程内核心 job，func 延迟导入避免与 scheduler 循环引用）
  + `EXTERNAL_SPECS`（3 个 systemd timer 元数据，单一事实源）
  + `register_core_jobs(sched)`（遍历 spec 逐条 `add_job(replace_existing=True)`；balance_sync 带 `next_run_time`）。
- `intelligence/scheduler.py`：`start_scheduler()` 里 17 段命令式 `add_job`（15 核心 + CronTrigger 等）收成
  `register_core_jobs(scheduler)` 一行；启动日志改为「共 N 个定时任务 (核心 15 + 采集 batch M)」；
  采集 `batch_crawl_*` 仍由 sources 动态生成（未动）。
- `dashboard/ops.py`：`EXTERNAL_TIMERS` 改读 `EXTERNAL_SPECS`（与注册表同源）。
- 测试：`tests/test_job_registry.py` 4 项（id 唯一/trigger 可用/外部 spec/register_core_jobs/ops 同源）。
- 下一步：C（C1 routes 拆分 → C2 待审源统一 → C3 channel quirks → C4 配置收敛 → C5 观察卡）。

### 7.2 Phase C1（2027-01-01 同日）：`dashboard/routes.py` 按域拆分

- 4863 行单文件 → `dashboard/api/` 9 个 router 子模块（`pages / channels / usage / accounts /
  suggestions / intel / keys / settings / eval`）+ `common.py`（共享 helpers/常量）；`dashboard/routes.py`
  保留为聚合入口（`router` + 旧导入名 re-export，测试/onboarding 兼容）。
- 纯机械搬迁：83 个端点 + 104 个函数逐一搬运，拆分前后 OpenAPI 路由表完全一致（109 条 method+path diff 为空）；
  同步 `STATIC_DIR` / `REPORTS_DIR` 路径（深一层）。`api/__init__.py` 聚合 prefix `/dashboard`。
- 文档：`docs/dev/architecture.md` 看板层小节更新。
- 下一步：C2 待审源统一（`promotion` / `capability` 进 `/api/suggestions/unified`）。

### 7.3 Phase C2（2027-01-01 同日）：待审源统一（五源建议中心）

- `dashboard/suggestions_unified.py`：`SOURCE_PROMOTION` / `SOURCE_CAPABILITY` 两源并入
  （`ALL_SOURCES` 五源）。`list_unified` 支持 promotion（`promotion_review_queue`，status 映射
  pending→approved=0 / approved→action='approved' / rejected→action='rejected'）与 capability
  （`model_capabilities_log` 仅 `source='ai_infer'`，pending→0 / approved→1 / rejected→-1）；
  两源 `apply_mode=approve_applies_now`。
  - `approve_unified` / `reject_unified` 支持两源：promotion 批准复用 `_do_approve_promotion_review`
    （raw_data → ParseResult → `_save_promotion`，与 `/api/promotion-reviews/{id}/approve` 同源，
    intel 端点改为调同一 helper，不再两份逻辑）；capability 批准调 `crud.approve_capability_change`
    + commit + `route_engine.refresh_cache()`（返回 `applied`=tier 实际生效）。
- `dashboard/api/intel.py`：promotion-reviews 两端点改为委托共享 helper（保留 404/400/500 语义）。
- 看板：`app.js` `loadSuggestionsList` 来源标签加 `优惠审查` / `能力变更`，promotion 条目显示原文链接，
  「已批准待应用」只数两步式（model/group，避免把立即生效源误算进「一键应用」）；
  `approveSuggestion` 对三源立即生效给对应提示；情报页撤掉「优惠审查 / 待确认能力变更 / 待确认价行建议」
  三卡（换为指向运维页的提示卡），删除对应渲染/动作函数（296 行）；端点全部保留。
- 测试：`tests/test_suggestions_unified.py` 新增 3 项（五源列表 + status 过滤 / 两源批准 + 幂等 /
  两源拒绝 + 幂等）。
- 下一步：C3 channel quirks 收敛 → C4 配置收敛 → C5 观察卡归入运维总览。

### 7.4 Phase C3（2027-01-01 同日）：channel quirks 注册表

- `gateway/channel_quirks.py`（新）：`QUIRKS` 声明式表 6 条（有序，表内顺序即执行顺序）——
  `drop_params`(param) / `requires_reasoning_echo` / `sanitize_tool_history` /
  `sanitize_message_reasoning`(body) / `provider_type:local`(header) / `provider:sensenova`(base_url)；
  实现函数从 `gateway/proxy.py` 迁入（`_sanitize_*` / `_drop_params` / `_parse_drop_params` /
  `_fill_reasoning_content` / `_tool_content_text`），proxy 保留 re-export（旧测试/调用方兼容）。
- proxy 接线：`forward_request` 里 3 段 `if channel.get("sanitize_*")` + local 头特判 + drop_params +
  base_url env 特判收成四个入口调用：`apply_param_quirks` / `apply_body_quirks` /
  `apply_header_quirks` / `resolve_base_url`（`_resolve_effective_base_url` 改为 delegate）。
- 可观测：`quirk_catalog()` / `active_quirks(channel)`；`GET /api/channels` 每行加 `quirks` 字段；
  新增 `GET /api/channel-quirks` 目录端点。
- 测试：`tests/test_channel_quirks.py` 9 项；更新 `test_v6x_tool_history_sanitize` /
  `test_v6x_message_reasoning_sanitize` 的源码挂点断言（改为断言 proxy 调注册表 + 表内顺序）。

### 7.5 Phase C4（2027-01-01 同日）：配置收敛

- 优先级核实（以代码为准，非评估稿原措辞）：**`settings_runtime[DB] > 环境变量 > .env > 代码默认值`**
  （消费方读 runtime override 优先、缺失回落 `Settings`；`Settings` 内部 env > .env > 默认）。
- `db/settings_registry.py`（新）：`RUNTIME_KEYS` 12 键登记表（label / default / consumer /
  writable，含生产已有的只写计数键 `no_active_alert_counts`）；`WRITABLE_RUNTIME_KEYS`（7 键）
  成为 `dashboard/api/common.py::ALLOWED_RUNTIME_KEYS` 单一事实源；`unknown_keys()` / `precedence()` helper。
- `dashboard/ops.py`：`/api/ops/status` 新增 `config` 块（precedence / runtime_keys / overrides
  只回显 value_len / unknown_keys 漂移）。
- 调度周期核对：核心 15 job 由 `job_registry.core_specs()` 声明（`route_refresh_interval` /
  `health_probe_interval` 走 Settings，其余 spec 内 cron/interval）；采集 batch 走 DB
  `intel_sources.poll_interval`（回落 `DEFAULT_POLL_INTERVALS`）；3 个 systemd timer 走 unit 文件
  （只读）。均已文档化。
- 文档：新增 `docs/dev/config-precedence.md`（优先级 / runtime 键表 / 代码常量 / 调度周期来源表）；
  `architecture.md §5`、`api.md`（ops/status config 块）同步。
- 测试：`tests/test_settings_registry.py` 5 项。
- 下一步：C5 观察卡归入运维总览（大部分已随 A 完成：unroutable 已进 ops/status、自动入组观察卡已撤；
  收尾确认情报/评测页跳转与文档）。

### 7.6 Phase C5（2027-01-01 同日）：观察卡归入运维总览（收尾）

- 大部分已随 A/C2 完成：
  - 「发现但不可路由」→ `/api/ops/status.unroutable` + 运维总览卡（情报页原卡保留为下钻视图）；
  - 「自动入组观察」卡已撤（端点 `/api/ops/auto-join-metrics` 保留，总览 `counts.pending_ai_infer` 留数字）；
  - 「使用数据回流修正」已进统一建议中心（C2 五源 model 源 `origin=usage_feedback`），评测页保留「生成建议」按钮。
- 本次收尾：运维总览卡新增「配置 (runtime override)」区块（DB 覆盖键数 / 未知键漂移红色提示 / 键名列表，不回显值）；
  `dashboard.md` 系统总览描述同步。
- **C 序列（C1 拆分 / C2 待审源统一 / C3 渠道怪癖注册表 / C4 配置收敛 / C5 观察收尾）全部完成。**

### 7.7 看板 UI 收尾（2027-01-01 用户反馈轮）

- 情报页：撤「待审项」提示卡（纯跳转无信息量，顶栏 badge 已覆盖）；「发现但不可路由」整卡迁运维页
  （路由健康问题不是情报内容）——数据改走新端点 `GET /api/ops/unroutable`（服务端三态明细，
  与 `/api/ops/status.unroutable` 同源），删除前端 3 端点合成与 `NON_CHAT_KW_JS` / `isChatModelId` /
  `_priceKeyTails`（非聊天过滤收归 `gateway/group_rules.is_chat_model`）；周报 markdown 加排版 CSS
  （标题/表格/引用/代码/斑马纹）。
- 运维页：系统总览标题去掉版本 badge（commit 短 hash 仍留在 API `version` 字段）；
  「调度任务健康」卡合并进系统总览（折叠 `<details>`「调度任务明细」：环图 + 三态摘要 + 41 任务列表，
  标题行内联显示 健康/注意/过期/从未成功 计数）；新增「发现但不可路由」卡。
- 优惠审查批准去向：批准 → `promotions` 表 → 情报页「优惠情报」可见；但同 URL 24h 内 / 7 天内相似
  （≥0.50）会被 `_save_promotion` 去重跳过（只标 `approved` 不新增行）。生产 pending #15
  （sensenova token-plan，conf 0.35，内容为「套餐加载中」无价格）属此列且无信息量 → 建议拒绝；
  待审建议卡上补一行批准去向提示。
- 指标口径速查：补 `reasoning`（思考 token，此前 `mdTitle('reasoning')` 无定义）；`CARD_DEFS` 改为
  按页面分组并更新到当前 26 张卡片口径（含 系统总览 / 调度任务明细 / 发现但不可路由 / 待审建议五源 /
  评测两卡 等）；速查卡按「指标 / 卡片 · 页面」分组渲染。
- 测试：`tests/test_dashboard_ui_layout.py` 7 项；`tests/test_ops_entry.py` 补 `_unroutable_buckets` /
  `ops_unroutable` 断言。

### 7.8 看板 UI 收尾第二轮（2027-01-01 用户反馈：需人工 chip + 任务明细降噪）

- 「需人工 1」口径澄清：它不是调度任务（job 健康只有 healthy/warning/stale/unknown 四态，
  `job 41 = healthy 40 + warning 1` 已闭合），而是 `cooldown_manager.snapshot()` 中
  `needs_human=True` 且未 manual_disabled 的**账号数**（余额不足 / Key 失效 / 模型不支持，
  详见下方「待处理」卡）。前端 chip 改名「需人工账号 N」+ tooltip，并加 `| 账号:` 分组标签
  与调度任务健康 chip 分开；「冷却中」同理改「冷却中账号 N」。账号分组**恒显**（0 也显示、仅不高亮）——
  首次上线时为 0 时整组消失被误认为功能缺失；另注：cooldown 状态为内存态，重启清零（20:14 重启后
  needs_human 1→0），不是 chip 丢失。
- 「调度任务明细」降噪：列表只列需关注任务（失败中 / 过期 / 注意 / 从未成功），健康任务折叠进
  `<details>`「其余 N 个健康任务」；无异常时显示 ✓ 一行。摘要环图 / 内联计数保持全量口径。
- 文档：`dashboard.md §3` 同步；测试 `tests/test_dashboard_ui_layout.py` 补第 8 项。
