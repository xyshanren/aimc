# 配置优先级与调度周期来源（C4，2027-01-01）

> 回答两个问题：某个配置值到底从哪来？某个定时任务多久跑一次、在哪改？

## 1. 配置生效优先级（高 → 低）

```
settings_runtime[key]  (DB 表 settings_runtime, 无需重启)
  >  环境变量 (AIMC_* / OPENAI_* / AIMC_MASTER_KEY)
  >  .env 文件
  >  代码默认值 (config.py 字段默认 / 模块常量)
```

- **Settings（`config.py`）内部**由 pydantic-settings 决定：环境变量 > `.env` > 默认值。
  字段默认加 `AIMC_` 前缀（`env_prefix="AIMC_"`）；例外：
  `AIMC_MASTER_KEY`、`AIMC_API_KEY`、`AIMC_DASHBOARD_TOKEN`（显式 `validation_alias`）、
  `OPENAI_API_KEY` / `OPENAI_BASE_URL`（业界标准名，不加前缀）。
- **只有 `db/settings_registry.py` 登记的键**才会被 `settings_runtime` 覆盖：消费方读
  runtime override 优先，缺失时回落 `settings.*`（即 env/.env/默认）。未登记的键不会被 DB 覆盖。
- 改 runtime 键无需重启（alerter 有进程内缓存，`POST /api/cache/refresh` 同步刷新；
  其余消费方按自身 TTL/每次读 DB）。
- `GET /api/ops/status` 的 `config` 块列出 DB 里所有 runtime override 键、是否登记（`unknown_keys`
  即配置漂移）及 `precedence` 字符串；只回显长度，不回显值（可能是密钥/URL）。

### 1.1 运行时键注册表（`db/settings_registry.py::RUNTIME_KEYS`）

| key | 用途 | 回落 | 消费方 | dashboard 可写 |
|---|---|---|---|---|
| `alert_channel` | 告警通道（log/bark/feishu/serverchan） | `AIMC_ALERT_CHANNEL`，默认 `log` | `intelligence/alerter.py` | ✔ |
| `bark_key` | Bark device key | `AIMC_BARK_KEY` | `intelligence/alerter.py` | ✔ |
| `bark_server` | Bark 服务地址 | `AIMC_BARK_SERVER` | `intelligence/alerter.py` | ✔ |
| `serverchan_key` | Server 酱 SendKey | `AIMC_SERVERCHAN_KEY` | `intelligence/alerter.py` | ✔ |
| `feishu_webhook_url` | 飞书机器人 webhook | `AIMC_FEISHU_WEBHOOK_URL` | `intelligence/alerter.py` | ✔ |
| `price_alert_threshold` | 价格波动告警阈值 (%) | `AIMC_PRICE_ALERT_THRESHOLD_PCT`，默认 30.0 | `intelligence/price_alert.py` | ✔ |
| `router_score_weights` | 路由 score 5 维权重 (JSON) | `gateway/router.py` 默认权重 | `gateway/router.py` | ✔ |
| `embeddings_usage_caps` | embeddings/rerank 用量上限 (JSON) | 空 dict（不限额） | `gateway/embeddings.py` | ✘（迁移/脚本写） |
| `intel_prescreen` | 情报预筛开关/阈值 (JSON) | 默认关 `{enabled:false}` | `intelligence/prescreen.py` | ✘（脚本写） |
| `intel_prescreen_stats` | 情报预筛运行统计 | （只写，非配置） | `intelligence/prescreen.py` | ✘ |
| `onboarding_done` | 初始化引导完成标记 | 未完成 | `dashboard/onboarding.py` | ✘ |
| `no_active_alert_counts` | no_active 告警抑制计数 | （只写，非配置） | `intelligence/v44_alerts.py` | ✘ |

- `dashboard 可写` = `writable=True` → 自动进入 `ALLOWED_RUNTIME_KEYS`
  （`dashboard/api/common.py`，`PUT /api/settings/runtime` 白名单）。
- 新增 runtime 键：注册表加一条 → 消费方 runtime 优先读 →（可选）`writable=True` → 测试。

### 1.2 不进 `.env` 的代码常量

| 常量 | 位置 | 说明 |
|---|---|---|
| `QUIRKS`（渠道怪癖表） | `gateway/channel_quirks.py` | 逐渠道开关在 DB `channels` 列，表本身是代码 |
| `REASONING_EFFORT_ALLOWED` | `gateway/proxy.py` | reasoning_effort 放行白名单 |
| `THINKING_FIELDS_TO_STRIP` | `gateway/proxy.py` | 请求侧剥离的 thinking 字段 |
| `DEFAULT_POLL_INTERVALS` | `intelligence/sources/base.py` | 采集源未配 `poll_interval` 时的回落间隔 |
| `EXTERNAL_SPECS` | `intelligence/job_registry.py` | 3 个 systemd timer 只读元数据（真实触发在 unit 文件） |

## 2. 调度周期来源（`/api/ops/jobs` 清单同源）

| 任务类别 | 声明/周期来源 | 改周期的方式 |
|---|---|---|
| 15 个进程内核心 job | `intelligence/job_registry.py::core_specs()`（Phase B 单一事实源） | 改 spec；settings 驱动的间隔见下 |
| `refresh_route_cache` | `settings.route_refresh_interval`（默认 300s） | `.env` `AIMC_ROUTE_REFRESH_INTERVAL`（重启） |
| `channel_health_probe` / `quota_recovery_probe` | `settings.health_probe_interval`（默认 60s） | `.env` `AIMC_HEALTH_PROBE_INTERVAL` |
| `balance_sync` | `BALANCE_SYNC_TICK_MINUTES`（代码常量） | 改常量 |
| 其余核心 job（cron/固定间隔） | spec 内 `_cron(...)` / `_interval(...)` | 改 spec |
| 采集 `batch_crawl_<provider>_<interval>` | DB `intel_sources.poll_interval` 优先；未填回落 `DEFAULT_POLL_INTERVALS[source_type]` | 看板/`POST /api/sources/{provider}/interval`（写 DB） |
| 3 个 systemd timer | unit 文件（`aimc-backup.timer` 03:30 / `aimc-ops-guard.timer` 09:00 / `aimc-weekly-report-system.timer` 周一 09:00） | `systemctl edit`（看板只读展示） |

- 进程内 job 注册在 `intelligence/scheduler.py::start_scheduler()` → `register_core_jobs()`；
  采集 batch 由 sources 动态生成并按 `_prune_stale_crawl_jobs` 清理残留。
- 统一视图/手动触发：`GET /api/ops/jobs`、`POST /api/ops/jobs/{id}/run`（仅进程内；外部 timer 只读 400）。

## 3. 快速判断“这个值从哪来”

1. 运维总览 `GET /api/ops/status` → `config.overrides` 里有没有这个键（DB 覆盖）；
2. 没有 → 看 `AIMC_*` 环境变量 / `.env`（`config.py` 字段名）；
3. 还没有 → 代码默认（`config.py` 字段默认值或上表常量）。
