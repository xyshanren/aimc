# Dashboard 使用指南

> 受众：部署好 AIMC 后用浏览器访问 dashboard 的用户
> 前提：AIMC 已配置 `AIMC_DASHBOARD_TOKEN`（见 [configure.md](configure.md)）

访问 `http://<your-host>:18080/dashboard/`，输入 token 登录（token 存 localStorage）。

Phase 3 起（2026-09-05）看板为**侧边栏 6 页哈希路由**（概览 / 成本 / 用量 / 渠道 / 情报 / 运维），
只轮询当前页；顶栏有全局时间范围 24h/7d/30d 切换（URL + localStorage 持久化）。

## 卡片速览（按侧边栏页面）

| 页 | 卡片 | 见下面 § |
|----|------|----------|
| **概览** | 今日摘要 / 实时状态 KPI（总 Token·请求数·Cache 命中率·Cache 节省）/ 标价 vs 实付趋势 / Top 模型 / 分组概览 | §2 · §4b |
| **成本** | 成本审计（按模型 / 按分组 / 按用户 tab，V6.0） | §4b |
| **成本** | Cache 节省明细（环图 + 渠道表） | §2 |
| **用量** | 用量统计（每日请求柱图 + 日表） | §4 |
| **用量** | 路由成功率（Agent 视角，原「组路由命中率」） | §5 |
| **用量** | 请求日志（状态过滤 + model 搜索 + 分页；行点开「详情」抽屉看转录，Phase 3b） | — |
| **渠道** | 渠道 + 价格（搜索过滤） | — |
| **渠道** | Model Registry + Groups（tier / capabilities / ctx） | — |
| **情报** | 优惠情报（已过滤低置信度垃圾条目） | §7 |
| **情报** | 周报（每周一 09:00 生成 + 飞书推送；markdown 美化渲染。原「待审项」提示卡已撤、原「发现但不可路由」已迁运维页） | §7 |
| **运维** | 系统总览（调度器 / 外部 systemd timer 只读 / 备份 / 周报+推送状态 / 配置 runtime override / 待处理 / 不可路由摘要；顶部 chip 分两组：调度任务健康（job / healthy / warning / stale / unknown）与 `\| 账号:` 分组（需人工账号 N / 冷却中账号 N，账号口径、0 也恒显仅不高亮）；卡内折叠「调度任务明细」——原「数据新鲜度」「调度任务健康」已并入；标题不显示版本号） | §3 |
| **运维** | 发现但不可路由（三态 A/B/C，路由健康视图；2027-01-01 从情报页迁入） | — |
| **运维** | 🔴 待处理（余额不足 / Key 失效 / 智能探活状态 — 一键人工干预，V4.9） | §9 |
| **运维** | 24h 瞬时冷却记录（V6.3.1，自愈型抖动留痕） | — |
| **运维** | 待审建议（五源统一：model / group / price / promotion / capability，C2 2027-01-01） | §1 |
| **运维** | 账号管理（渠道账号增删 / 过期扫描 / 限额预警并入本卡） | §7 |
| **运维** | Key 管理（V4.8 多用户） | §6 |
| **运维** | 采集源管理（V4.8.3） | §8 |
| **运维** | 指标口径速查（指标字典 + 卡片口径，按页面分组） | — |

---

## §1 待审建议（五源统一建议中心，C2 2027-01-01）

**位置**：运维页「待审建议」卡（读 `GET /dashboard/api/suggestions/unified`）

**五源**（每条带来源标签 + origin）：
- `model` / `group` — 方案A 模型分组建议（两步：批准 → 「一键应用已批准」才改库）
- `price` — intel 待确认价行建议（**批准即生效**：写价行 + 刷该渠道路由缓存）
- `promotion` — 低置信度优惠审查（**批准即生效**：入 promotions 表 → 情报页「优惠情报」可见；
  同 URL 24h 内 / 7 天内同事件会被去重跳过（此时仅标 approved 不新增行）；拒绝仅留底）
- `capability` — AI 推断的待确认能力变更（**批准即生效**：tier/create/status 会改库并刷路由缓存，
  其余字段仅结案归档）

**显示**：
- 卡头数字 = 待审条数（顶栏 badge 同源）
- 列表每条：来源 / 标题 / 变更类型 / 变更内容
  （`当前 → 建议`；入组、移出组显示目标组）/ 理由 / 置信度
- 已批准但还没应用的建议不在待审列表里，卡片顶部会提示「另有 N 条已批准待应用」
  （只数两步式的 model/group；立即生效的三源不参与「一键应用」）

**操作**：
1. 看理由 → 点 "批准" 或 "拒绝"（model/group 批准只改状态，不动库；其余三源批准立即生效）
2. 已批的建议 → 点 "一键应用已批准" 才真正改库（tier / 组成员），改完立即刷新路由缓存
3. 结果弹窗里的 `未应用 (保持已批准)` = 后端什么都没改（组已不存在 / 模型已不是该组成员），
   这类建议保持"已批准"等人工处理（2026-12-09 修复：此前会被误标成"已应用"，成员没出组，
   下轮周建议又生成同一条）

> 情报页原「优惠审查 / 待确认能力变更 / 待确认价行建议」三张审批卡已撤（避免双入口），
> 原端点 `/api/promotion-reviews*`、`/api/pending-review*`、`/api/price-suggestions*` 保留。

**调参**：见 [operations.md §建议系统](operations.md#建议系统)。

## §2 Prompt Cache 节省

**显示**：
- 节省金额 ¥X.XXXX（最近 7 天）
- Cache token 数 + 命中率 %（按 channel + TOP 10 model）

统计口径：OpenAI 风格 `cached_tokens` 与 Anthropic 风格 `cache_read` 都算命中
（2026-08-21 起纳入；`cache_creation` 是写缓存成本不算节省）。

**怎么读**：
- `siliconflow_aggregator` 命中率 4.6% → 节省 ¥0.003
- `Qwen/Qwen3-32B` 是 cache 最积极的 model

**调优**：高命中率说明你的 system prompt / 多轮对话有重复 prefix（适合 cache）。
AIMC 自动注入 cache 标记（见 [usage.md §7](usage.md)），无需客户端配置。

**API**：`GET /dashboard/api/cache/stats?days=7`（同 dashboard 显示的数据）。

## §3 数据新鲜度（现名「调度任务明细」，已折叠进系统总览卡）

**位置**：运维页 › 系统总览卡 › 折叠「调度任务明细」（标题行内联显示 健康/注意/过期/从未成功 计数）

**显示**：每个 apscheduler job 的 `last_success_at` 距今多久（默认只列需关注任务：失败中 / 过期 / 注意 /
从未成功；健康任务折叠在「其余 N 个健康任务」里。摘要行的 healthy 计数始终是全量口径）

**健康度颜色**（周期感知，`db/job_health_ops.classify_health`，与 `/api/jobs/health` / 系统总览同口径）：
- 🟢 healthy：距上次成功 ≤ 1.5× 周期（周期未知的高频 job 回落 < 1 天）
- 🟡 warning：1.5× ~ 4× 周期（周期未知：1–3 天）
- 🔴 stale：> 4× 周期（周期未知：> 3 天）
- ⚪ unknown：从没跑过

（周期 = `batch_crawl_*_<秒>` 的秒数 / `weekly_*` 7 天 / `monthly_*` 30 天；其余 job 无周期走固定阈值。
注：部署重启后 interval 触发会重锚到「重启时刻 + 周期」，日级 job 可能短暂 warning，次日自愈。）

**怎么用**：
- 🔴 = 该 job 失败了，看 `journalctl -u aimc -n 50` 查原因（系统级 unit）
- 🟡 = 该 job 超过 1.5 个周期没成功（数据可能过期；注意部分 job 如
  batch_crawl_siliconflow_43200 调度间隔长，偶尔 warning 是正常的）
- job 列表含 batch_crawl_<provider>_<interval>（V4.8.3 按 provider × 轮询间隔分组）
  + refresh_route_cache + check_key_rotation +
  cross_source_detection + monthly_official_audit + weekly_suggest_changes

**API**：`GET /dashboard/api/data-freshness`。

## §4 用量统计

**显示**：
- 每天请求数 / input token / output token / 平均延迟（最近 7 天）
- Chart.js 柱状图（每日请求，Phase 3 起）+ 日表

**怎么读**：
- 请求数突增 → 可能上游有优惠活动 / 爬虫异常
- 平均延迟 > 2s → 上游响应慢或本地网络问题

## §4b 成本审计（V6.0 Phase 2）

**显示**：
- KPI：实付（按渠道实际计费）/ 官方标价（按 registry 标价估算）/ 节省（标价 − 实付）/ 标价覆盖率
- 标价 vs 实付趋势双线图在概览页（Phase 3 指标重组时收敛，成本页聚焦 KPI + 明细）
- 按模型 / 按分组 / 按用户三个 tab 下钻（请求 / token / 实付 / 标价 / 节省 / 单行覆盖率）

**按用户 tab**（V6.1+ 并入原右栏「按人用量」卡）：
- 每行 = 一个调用方（caller）：Input / Output / 请求 / Token / 实付 / 标价 / 节省 / 覆盖率
- 走全局 `AIMC_API_KEY` 的请求显示为 `(未鉴权/legacy)`
- **点用户行展开该用户各 key（label）的明细**：请求 / Input / Output / Token / 实付

**怎么读**：
- 免费模型（glm-4.7-flash 等）标价为 0 → 节省 0 是真实结论，不是数据缺失
- 标价未知的模型（如 kimi-k3）节省列显示「标价未知」，不计入节省总额；总覆盖率 < 50% 时 KPI 变黄提醒补数据
- 节省大 = 免费/订阅渠道承接了本应按标价计费的流量（口径不含缓存/时段折扣，是上界估计）

**补标价**：`model_registry.list_input_price / list_output_price` 直接 UPDATE 即可
（迁移脚本 `db/migrations/2026_09_03_v60_phase2_cost_audit.py` 的 LIST_PRICES 表可作参考；
迁移只写 NULL 行，不会覆盖手工值）。

## §5 组路由命中率（现名「路由成功率」）

**显示**：tier:xxx / scene:xxx 调用频次 + 跳到 fallback_chain 下一候选的次数（指标统一 Phase 1 起卡片更名「路由成功率」，Agent 视角口径）

**怎么用**：
- "tier:flagship 命中率 100%" → 没有 fallback 触发
- "tier:balanced fallback 5 次" → 该组某些候选不可用（限额 / cooldown）

**调优**：如果某 tier fallback 频繁，调路由 score 权重或加账号。

## §6 Key 管理（V4.8 多用户）

> V6.1+：原右栏「按人用量」卡已并入中栏成本审计的「按用户」tab（含 key 下钻），见 §4b。

**Key 管理**：用户列表 + 每人的 key（前缀脱敏）/ admin 标记 / 日月限额 / 最后使用时间。
- **创建**：卡顶部「+ 新建 Key」表单（username 必填，label 区分工具/场景，可选 admin
  与日/月限额）——明文只显示一次，弹窗内复制保存
- 吊销：点对应 key 的「吊销」按钮，立即失效不可恢复

发 key 也可以用 CLI（见 [configure.md §4](configure.md#4-多用户-key-管理v48)）或
`POST /dashboard/api/keys`（V6.1，见 [agent-api.md](../agent-api.md)）。

**API**：`GET /dashboard/api/keys`、`POST /dashboard/api/keys`、`POST /dashboard/api/keys/<id>/revoke`。

## §7 账号管理 / 能力变更（已并入待审建议） / 优惠情报

**账号管理**：渠道账号增删、key 轮换、过期扫描（折叠卡片）。
- 加账号的 provider 下拉 = 已有渠道 + 渠道目录未建渠道（标"新渠道"）——选新渠道
  提交时自动建渠道 + 价格行 + 限流配额 + 模型组种子（与初始化配置页同一条龙）

**待确认能力变更**（C2 2027-01-01 起并入运维页「待审建议」`source=capability`）：
AI 从厂商页面推断的模型能力变化（tier / capabilities / context 等），人工「批准」后
tier/create/status 会写入 registry 并同步模型组，其余字段仅结案归档（`GET /api/pending-review` 端点保留）。

**Model Registry + Groups（渠道页，V6.17 增强可编辑）**：
- 全新部署配完渠道后模型组会自动种子（按目录 tier 入组），不必手动跑 seed 脚本；
  若组为空（存量升级场景），卡内空态有「初始化默认模型组」按钮一键补种（幂等，只补缺失）
- 手动调整：每个组卡成员行有 priority 输入框（可内联改位次，越小越优先）+「移出」按钮（软删，可重新加入）；组卡底部有「+ 加成员」下拉 + priority 输入框（V6.17d：候选由服务端按组定义算 —— tier / 能力 / 上下文 / require_vision + 策展 tier 白名单，与路由同源，不会选到路由会跳过的死成员；priority 预填建议值，改名模型自动继承旧行排位）；卡底「+ 新建组」表单可建自定义 `tier:`/`scene:` 组
- 变更后自动刷新路由缓存（立即生效）；`POST /api/onboarding/seed-groups` 仅供按钮触发，
  不会改动已策展的组成员

**优惠情报**：各厂商活动列表。**默认只显示可信条目**（AI 解析置信度低的 flagged
条目已过滤；`GET /api/promotions?include_flagged=true` 可查全部）。无标题的解析
结果不再入库（源头治理，2026-08-21）。
- 同一厂商同名活动自动去重：写入时按 (provider, title) 查 7 天窗口去重，读取时
  按 (provider, title) 取最新一条，避免重扫重复刷屏（2026-08-21 起）。
- 条目附「查看原文 ↗」链接，点击跳转采集源页面（2026-08-21 起）。

## §8 采集源管理（V4.8.3）

**位置**：运维页

**显示**：全部 37 个采集源的 provider / 类型（API / HTML）/ 轮询间隔 / 状态 /
最后检查时间 / 错误次数 / 连续无变化次数。

**操作**：
- 「采集」— 立即触发该 provider 的所有源（不等定时器，后台 fire-and-forget）
- 「禁用 / 启用」— 按 provider 切换（写 DB `status=disabled`，scheduler 跳过禁用源）

**注意**：
- 连续无变化 ≥ 4 次的源会自适应降频（4 倍间隔；≥ 10 次降为 8 倍），前端黄色
  badge 提示，无需手动处理
- 调整轮询间隔暂无 UI 按钮，走 API（`POST /dashboard/api/sources/{provider}/interval`，
  重启后生效，见 [dev/api.md](../dev/api.md)）

**API**：`GET /dashboard/api/sources`。

---

## 调参速查表

| 想做什么 | 在哪改 | 生效时间 |
|---------|--------|----------|
| 调整 score 5 维权重 | `PUT /api/settings/router-score-weights`（⚠️ **无看板 UI**，仅 REST / agent 可调） | 60s 内 refresh cache |
| 调整某 channel 是否启用 | Dashboard "账号管理" 或 `UPDATE channels SET status='disabled'` | 立即生效（refresh cache） |
| 调整某 account 是否启用 | 同上 | 同上 |
| 修改限额 | Dashboard 运维页「账号管理」卡（限额预警展示）或 `UPDATE account_quotas` | 立即生效 |
| 启用/关闭采集 | `.env` `AIMC_CRAWL_ENABLED` | 重启 |
| 修改告警阈值 | `.env` `AIMC_PRICE_ALERT_THRESHOLD_PCT` | 重启 |

## API 速查

所有端点见 [dev/api.md §Dashboard API](../dev/api.md)。

常用：
- `GET /dashboard/api/channels` — 渠道列表
- `PUT /api/settings/router-score-weights` — 改 score 权重（无看板 UI，走 REST/agent）
- `POST /api/cache/refresh` — 立即刷新路由缓存（不等 TTL）
- `GET /dashboard/api/cache/stats?days=7` — cache 节省
- `GET /dashboard/api/data-freshness` — job 健康度
- `GET /dashboard/api/suggestions?status=pending` — 待审路由建议（model+group 两源）
- `GET /dashboard/api/suggestions/unified?status=pending` — 建议中心五源统合（model/group/price/promotion/capability，C2）
- `GET /dashboard/api/stats/per-user?days=7` — 按调用方用量 + key 明细（成本审计按用户 tab 数据源之一）
- `GET /dashboard/api/usage/cost-by-model?days=7` — 按模型成本审计（V6.0）
- `GET /dashboard/api/usage/cost-by-group?days=7` — 按分组成本审计（V6.0）
- `GET /dashboard/api/usage/cost-by-user?days=7` — 按用户成本审计（V6.0）
- `GET /dashboard/api/usage/cost-trend?days=7` — 按天成本趋势（V6.0）
- `GET /dashboard/api/keys` — 用户 key 列表（脱敏）
- `GET /dashboard/api/stats/group_routing` — 组路由命中分布
- `GET /dashboard/api/promotions` — 优惠情报（默认过滤低置信度）
- `GET /dashboard/api/sources` — 采集源列表（V4.8.3）
- `GET /dashboard/api/pending-summary` — 🔴 待处理 tab 总览（V4.9）
- `GET /dashboard/api/cooldown/needs-human` — needs_human 详情列表（V4.9）
- `POST /dashboard/api/cooldown/{aid}/ack-recover` — 人工确认恢复（V4.9）
- `POST /dashboard/api/accounts/{aid}/manual-disable` — 人工禁用账号（V4.9）
- `POST /dashboard/api/accounts/{aid}/manual-enable` — 解除人工禁用（V4.9）

---

## §9 🔴 待处理（V4.9 P5 新增）

**位置**：运维页，卡片标题有红色 badge 显示总待处理数（如 `🔴 待处理 3`）；顶栏另有持久待处理 badge（V6.3.1 起排除自愈型瞬时冷却）。

**作用**：聚合 6 类需要关注的项，让你一眼看到哪些账号因什么原因需要人工干预（**不用翻日志/重启服务**）：

| 类别 | 含义 | severity |
|------|------|----------|
| 💰 余额不足 | 累计失败 ≥ 阈值（如 quota 2 次）→ `needs_human=true` | danger |
| 🔑 Key 失效 | auth 失败（如 invalid_api_key / 401） | danger |
| 🧩 模型不支持 | model_not_found / 已下架 | warning |
| ⚠️ 自动冷却中 | 自愈中的冷却（如 5xx / 网络） | warning |
| 🚫 人工禁用 | dashboard 手动禁用的账号 | info |
| ⏳ 配额桶隔离中 | 模型级配额耗尽（Token Plan/每日额度等）按模型桶隔离，不设账号级冷却 —— V6.17 新增类目，原先这类状态完全不可见 | warning |

**每条 needs_human 显示 2 个按钮**（V6.17 起「⚠️ 自动冷却中」的 cooldown_degraded 条目也有确认恢复按钮；配额桶隔离条目的确认恢复会越过迟到成功护栏复位清桶）：
- **确认恢复**：调 `POST /api/cooldown/{aid}/ack-recover` → `mark_success` + 立即探活（异步）
- **禁用**：调 `POST /api/accounts/{aid}/manual-disable` → 路由永久排除

**30s 自动刷新**，无需手动点。

### 工作原理

- 错误分类器（`gateway/error_classifier.py`）8 种 ErrorCategory 把上游失败分类
- CooldownManager 5 状态机：healthy / failing / degraded / needs_human / manual_disabled
- 智能探活 job `channel_health_probe`（每 60s，仅探 `accounts_due_for_probe()` 的 account，needs_human 不主动探）写 `account_health_log` 表

### 操作流程示例

余额不足场景：
1. 用户请求触发 `quota_exhausted` → 1 次 mark_failure, 冷却 1h
2. 同一账号第 2 次仍 429 → 累计 2 次 ≥ `AIMC_NEEDS_HUMAN_QUOTA_THRESHOLD=2` → `needs_human=true`
3. Bark/Server酱/飞书推一条 1h 静默告警（throttle key = `needs_human:{channel}:{error_type}`）
4. Dashboard 「🔴 待处理」badge 变红，显示「💰 余额不足 N」+ 账号/channel/错误消息
5. 充值后点「确认恢复」 → 立即探活一次确认余额 OK → 移除此条

### 相关 API

- `GET /dashboard/api/pending-summary` — 聚合总览（本卡片数据源）
- `GET /dashboard/api/cooldown/needs-human` — 详情列表（弹窗用）
- `POST /dashboard/api/cooldown/{aid}/ack-recover` — 确认恢复
- `POST /dashboard/api/accounts/{aid}/manual-disable` — 人工禁用
- `POST /dashboard/api/accounts/{aid}/manual-enable` — 解除禁用
