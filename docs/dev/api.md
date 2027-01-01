# API 端点参考

> 受众：想调 AIMC API（OpenAI SDK 调用 + Dashboard HTTP 调用）
> 前提：本地或远程 AIMC 已部署

## 网关 API（OpenAI 兼容）

**基础 URL**：`http://<host>:18080`

**鉴权**：如果配置了 `AIMC_API_KEY`，所有 `/v1/*` 请求需带 `Authorization: Bearer <key>`。

V4.8 起支持多用户 key：`aimc-` 前缀的 key 先查 `api_keys` 表（SHA256 匹配，命中记
`caller_id` 并检查个人日/月限额），否则回退 legacy `AIMC_API_KEY`（无 caller 记账）。
见 [user/configure.md §4](../user/configure.md)。

### POST /v1/chat/completions

OpenAI Chat Completions 协议，AIMC 网关透传。

```bash
curl -X POST http://localhost:18080/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $AIMC_API_KEY" \
  -d '{
    "model": "tier:flagship",  # 或具体 model 名 "deepseek-v4-pro"
    "messages": [{"role": "user", "content": "Hello!"}],
    "max_tokens": 100,
    "stream": false,
    "temperature": 0.7
  }'
```

**Model 名**：
- 具体 model：`deepseek-v4-pro` / `qwen3-32b` / `glm-5.2` 等
- 模型组：`tier:flagship` / `tier:balanced` / `tier:vision` / `scene:code` 等
- 本地 model：本地服务（Ollama / vLLM / LM Studio / llama.cpp）接入见 `.env.example`
  的「本地模型服务」段（base_url 覆盖 + `scripts/seed_local_channel.py`）

**响应头**（AIMC 加）：
- `X-AIMC-Actual-Model`: 实际命中的 model
- `X-AIMC-Actual-Channel`: 实际命中的 channel
- `X-AIMC-Actual-Group-Id`: tier:/scene: 路由时的组 ID
- `X-AIMC-Actual-Tier`: model 的 tier 等级（T0/T1/T2/T3/T4）
- `X-AIMC-Actual-Capabilities`: model 的能力列表（JSON）

### GET /v1/models

```bash
curl http://localhost:18080/v1/models -H "Authorization: Bearer $KEY"
```

返回 AIMC 支持的模型列表（OpenAI 兼容格式）。

**默认模式只返回路由组（group），不返回精确模型**：

- `data[]` 每项是 `tier:flagship` / `tier:light` 等组，`aimc_metadata.type = "group"`；
- group 的 `aimc_metadata` 里有 `min_context`（组准入阈值），**没有**模型级 `context_length`；
- `data_groups[]` 为兼容旧字段保留的组摘要。

**获取模型级上下文长度（context_length）**：

1. 展开精确模型：`GET /v1/models?include_models=true`
   —— 除 group 外追加每个精确模型，上下文长度在
   `aimc_metadata.context_length`（整数，tokens；缺失时为 `null`）：

   ```json
   {
     "id": "glm-4.7-flash",
     "object": "model",
     "owned_by": "glm",
     "aimc_metadata": {
       "type": "model",
       "family": "glm",
       "tier": "T3",
       "context_length": 200000,
       "capabilities": ["general"],
       "modality": "text",
       "providers": ["glm_bigmodel", "modelscope_inference"],
       "groups": ["tier:light"]
     }
   }
   ```

2. 单模型/单组查询：`GET /v1/models/{model_id}`（如
   `GET /v1/models/glm-4.7-flash`），命中精确模型或组均返回 200，
   精确模型条目同样带 `aimc_metadata.context_length`；不存在返回 404。

> 注意：`context_length` 是 AIMC 扩展字段，位于 `aimc_metadata` 下，
> 不是 OpenAI `model` 对象的顶层标准字段；只读默认 `/v1/models` 的客户端拿不到它。
> 部分模型的 `context_length` 可能为 `null`（元数据未采集或非文本模型不适用）。
>
> **`context_length` 取值约定（2026-12-20）**：整数 tokens，**1M 统一写 `1048576`（2^20）**，
> 与模型 `config.json` 的 `max_position_embeddings` / SiliconFlow 定价页 `contextLen` 对齐
>（如 GLM-5.2/5.3/5.3-Flash、DeepSeek-V4-Pro/V4.1-Flash、Kimi-K3、Step-5-Preview 均为 1048576）；
> 256K=262144、128K 档位按同一 2 的幂口径（如 131072）或官方确切值填写，不使用营销整数近似值。

### POST /v1/systemone（V6.x，2026-12-31）

SenseNova Decision（`sensenova-decision`）决策端点，别名 `POST /v1/decisions`。**非 OpenAI 格式**
（`state` + `questions` + 可选 `assets`），四种题型 `choice` / `score` / `noul` / `box`。
完整契约（请求/响应字段、图片上传两种方式、限制、错误语义）见
[sensenova-decision-api.md](../sensenova-decision-api.md)。

> 该模型不能用 `/v1/chat/completions` 调（网关前置 400 `use_systemone_endpoint`）。

### GET /health

健康检查（无需鉴权）：

```bash
curl http://localhost:18080/health
# {"status":"ok"}
```

## Dashboard API（HTML 浏览器 + JSON 端点）

**基础 URL**：`http://<host>:18080/dashboard/`

**鉴权**：如果配置了 `AIMC_DASHBOARD_TOKEN`，所有 `/dashboard/*` 请求需带 token（3 种方式）：
- `Authorization: Bearer <token>`
- Cookie: `aimc_dashboard_token=<token>`
- Query: `?token=<token>`

### GET /dashboard/

主页面（HTML，浏览器访问）。

### GET /dashboard/api/channels

```bash
curl http://localhost:18080/dashboard/api/channels \
  -H "Authorization: Bearer $AIMC_DASHBOARD_TOKEN"
```

返回所有渠道列表（含 `id, name, provider, api_base, api_style, supports_prompt_cache, status,
drop_params, auto_drop_params, disable_thinking_pass_through, disable_thinking_inject, quirks`）。
`quirks`（C3，2027-01-01）为该渠道当前生效的渠道怪癖 key 列表（`gateway/channel_quirks.py` 注册表）。

### GET /dashboard/api/channel-quirks（C3，2027-01-01）

渠道怪癖注册表目录（`key / stage / label`），与 proxy 实际执行同源。

```bash
curl http://localhost:18080/dashboard/api/channel-quirks \
  -H "Authorization: Bearer $AIMC_DASHBOARD_TOKEN"
# {"count": 6, "items": [{"key": "drop_params", "stage": "param", "label": "..."}, ...]}
```

### PUT /dashboard/api/channels/{channel_id}

更新渠道字段（`api_base` / `api_style` / `supports_prompt_cache` / `status` / `priority`）。

```bash
curl -X PUT http://localhost:18080/dashboard/api/channels/1 \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $AIMC_DASHBOARD_TOKEN" \
  -d '{"api_base":"https://api.siliconflow.cn/v1","supports_prompt_cache":1}'
```

### GET /dashboard/api/cache/stats?days=7

```bash
curl 'http://localhost:18080/dashboard/api/cache/stats?days=7' \
  -H "Authorization: Bearer $AIMC_DASHBOARD_TOKEN"
```

返回：
- `period_days / total_input_tokens / total_cached_tokens / hit_rate_pct / saved_cost_cny`
- `by_channel`: 每渠道明细
- `by_model`: TOP 10 model 明细

### GET /dashboard/api/data-freshness

> ⚠️ 2026-11-04 晚起看板不再调用 — "数据新鲜度"卡已并入 `/api/jobs/health`
> （后者增补 `health` 分级 + `last_success_ago`，一次请求渲染摘要+全量）。端点保留向后兼容。

```bash
curl http://localhost:18080/dashboard/api/data-freshness \
  -H "Authorization: Bearer $AIMC_DASHBOARD_TOKEN"
```

返回 ~42 个 APScheduler job 的健康状态（`last_success_at` / `health`: healthy/warning/stale/unknown）。

### GET /dashboard/api/suggestions?status=pending

```bash
curl 'http://localhost:18080/dashboard/api/suggestions?status=pending' \
  -H "Authorization: Bearer $AIMC_DASHBOARD_TOKEN"
```

返回 `model_change_suggestions` + `group_change_suggestions` 列表（按 confidence DESC 排序）。

### POST /dashboard/api/suggestions/{type}/{id}/approve

批准建议（改 status: pending → approved）：

```bash
curl -X POST http://localhost:18080/dashboard/api/suggestions/model/1/approve \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $AIMC_DASHBOARD_TOKEN" \
  -d '{"reviewed_by":"dashboard_user"}'
```

### POST /dashboard/api/suggestions/{type}/{id}/reject

类似 approve，但 status → rejected。

### POST /dashboard/api/suggestions/apply-all

一键应用所有 status=approved 的建议（直接 UPDATE db，写 applied_at）：

```bash
curl -X POST http://localhost:18080/dashboard/api/suggestions/apply-all \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $AIMC_DASHBOARD_TOKEN" \
  -d '{"min_confidence":0.5,"reviewed_by":"dashboard_user"}'
```

### GET /dashboard/api/ops/status（V6.x，2027-01-01，Phase A）

统一运维入口「系统总览」—— 单端点聚合：`version`（git 短 commit）、`scheduler`（running / jobs_total /
health 计数 healthy/warning/stale/unknown）、`timers`（3 个 systemd timer 只读状态：active / last_run /
next_run）、`backups`（本地最新 + 心跳 `.last_backup_ok`）、`weekly_report`（最新周报 + 推送状态
`.last_publish.json`，首次推送前为 `null`）、`counts`（`cooldown` / `needs_human` 为**账号口径**：
`cooldown_manager.snapshot()` 中冷却中 / `needs_human=True` 且未人工禁用的账号数，与调度任务健康
不是同一口径；另有 pending_ai_infer / pending_promotions / pending_suggestions）、
`unroutable`（发现但不可路由：a_in_group / b_other / c_raw_only）、
`config`（C4：`precedence` 字符串、`runtime_keys` 计数、`overrides` 列表（key / label / known /
writable / value_len / updated_at，不回显值）、`unknown_keys` 配置漂移；见
[config-precedence.md](config-precedence.md)）。

### GET /dashboard/api/ops/jobs

统一任务清单：`process`（APScheduler 进程内 job，含 last_run/last_success/last_error/health）+
`external`（3 个 systemd timer，只读，`runnable=false`）。

### GET /dashboard/api/ops/backups

`local`（本地 `backups/` 列表 + 心跳）+ `cos`（COS `aimc-bp/` 列表，best-effort，配置缺失/网络失败
时 `available=false`）。

### GET /dashboard/api/ops/unroutable（2027-01-01）

「发现但不可路由」三态分桶明细（运维页路由健康卡数据源；与 `/api/ops/status.unroutable` 摘要同源）：
`a_in_group`（缺价行且在活跃组，优先处理）/ `b_other`（缺价行不在组）/ `c_raw_only`（仅 raw 键价行）
各为 `[{model_id, tier, status, in_group}]`，另 `non_chat`（非聊天类只计数不列）与 `count`。
替代旧前端 3 端点（registry/models + prices + registry/groups）客户端合成。

### POST /dashboard/api/ops/jobs/{job_id}/run

进程内任务立即执行（往 APScheduler 追加一次性 `date` job）。**外部 systemd timer 只读，返回 400**
（保持 systemd 定时触发，不开触发 API）。

CLI：`python scripts/aimc.py ops status|jobs|backups|run <job_id>`。

### GET /dashboard/api/suggestions/unified（V6.x，2026-12-31；C2 2027-01-01 扩五源）

建议中心多源统合：`model_change_suggestions`（model）+ `group_change_suggestions`（group）+
`price_change_suggestions`（price）+ `promotion_review_queue`（promotion）+ `model_capabilities_log`
（capability，仅 `source='ai_infer'`）五源归一为一个列表，每条带 `source` / `title` / `detail` /
`origin`（weekly / intel_auto / model_absence / usage_feedback / crawler / ai_infer / provider…）/
`confidence` / `apply_mode`（`approve_then_apply` 或 `approve_applies_now`）。
`source` 可选 `all`（默认）/ `model` / `group` / `price` / `promotion` / `capability`。

```bash
curl 'http://localhost:18080/dashboard/api/suggestions/unified?status=pending&source=all' \
  -H "Authorization: Bearer $AIMC_DASHBOARD_TOKEN"
# {"count": N, "items": [{"source": "model|group|price|promotion|capability", "id": 1, "title": "...", "detail": "...", ...}]}
```

- `POST /dashboard/api/suggestions/unified/{source}/{id}/approve` — model/group → `approved`（待「一键应用」）；
  **price → 立即写价行 + 刷该渠道路由缓存**；**promotion → 立即入 promotions 表**；
  **capability → 立即应用（tier/create/status 改库并刷路由缓存，其余仅结案归档）**
  （三者 `apply_mode=approve_applies_now`）
- `POST /dashboard/api/suggestions/unified/{source}/{id}/reject` — model/group/price 只标记不动数据；
  promotion → `approved=1, action=rejected`（不入库留底）；capability → `approved=-1`（不动 registry）

看板「运维 → 待审建议」卡与顶栏 badge 已改读 unified 端点；情报页原「优惠审查 / 待确认能力变更 /
待确认价行建议」三卡已撤（C2）；原 `/api/suggestions`、`/api/price-suggestions`、`/api/promotion-reviews`、
`/api/pending-review` 端点保留（向后兼容）。

### GET /api/settings/router-score-weights

读取当前 5 维权重：

```bash
curl http://localhost:18080/dashboard/api/settings/router-score-weights \
  -H "Authorization: Bearer $AIMC_DASHBOARD_TOKEN"
```

返回 `{weights, defaults, override, sum, description}`。

### PUT /api/settings/router-score-weights

修改权重（60s 内 router cache refresh 后生效）：

```bash
curl -X PUT http://localhost:18080/dashboard/api/settings/router-score-weights \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $AIMC_DASHBOARD_TOKEN" \
  -d '{"weights":{"W_PRICE":0.6,"W_QUOTA":0.15,"W_SUCCESS":0.15,"W_RECENCY":0.05,"W_PRIORITY":0.05}}'
```

校验：必须含 5 个 W_* 字段 + [0,1] 范围。

### POST /api/cache/refresh

立即刷新 router cache（不等 TTL）：

```bash
curl -X POST http://localhost:18080/dashboard/api/cache/refresh \
  -H "Authorization: Bearer $AIMC_DASHBOARD_TOKEN"
# {"status":"ok","channels":6,"models":117}
```

### GET /dashboard/api/settings/alert

读取告警 runtime override（`alert_channel` / `bark_key` / `feishu_webhook_url` 等）。

### PUT /dashboard/api/settings/alert

修改告警 override（白名单字段，`null` 删 override）。

### GET /dashboard/api/stats/per-user?days=7（V4.8）

按 caller 聚合用量（近 N 天）：

```bash
curl 'http://localhost:18080/dashboard/api/stats/per-user?days=7' \
  -H "Authorization: Bearer $AIMC_DASHBOARD_TOKEN"
```

返回 `{count, days, items: [{caller_id, username, request_count, input_tokens, output_tokens, total_tokens, total_cost, keys: [{key_id, label, request_count, ...}]}]}`。
`caller_id=NULL` 的行显示为 `(未鉴权/legacy)`（走全局 key 的请求）。
V4.8.1 起每行内嵌 `keys` 子数组（按 key label 下钻，key_id 为 NULL 的请求不入子数组）。

### GET /dashboard/api/keys（V4.8）

用户 + key 列表（脱敏，只含 `key_prefix`，永不返回 hash）：

```bash
curl http://localhost:18080/dashboard/api/keys \
  -H "Authorization: Bearer $AIMC_DASHBOARD_TOKEN"
```

### POST /dashboard/api/keys/{key_id}/revoke（V4.8）

吊销 key（立即失效，不可恢复）：

```bash
curl -X POST http://localhost:18080/dashboard/api/keys/3/revoke \
  -H "Authorization: Bearer $AIMC_DASHBOARD_TOKEN"
```

### GET /dashboard/api/stats/group_routing

组路由命中分布（近 7 天，按 `usage_logs.group_id` 聚合）：

```bash
curl http://localhost:18080/dashboard/api/stats/group_routing \
  -H "Authorization: Bearer $AIMC_DASHBOARD_TOKEN"
```

返回 `{summary, groups: [{group_id, request_count, model_distribution, channels_used, total_cost}], unmatched}`。
注：`tier:vision/glm-4.5v` 写法的 group_id 已归一化为 `tier:vision`（2026-08-21 起）。

### GET /dashboard/api/usage/cost-by-model?days=7（V6.0）

成本审计 — 按模型拆「标价 vs 实付 vs 节省」（V6.0 Phase 2，按官方标价降序）：

```bash
curl 'http://localhost:18080/dashboard/api/usage/cost-by-model?days=7' \
  -H "Authorization: Bearer $AIMC_DASHBOARD_TOKEN"
```

返回 `{days, totals, items: [{model, request_count, input_tokens, output_tokens, cost_yuan, list_cost_yuan, saved_yuan, list_known_requests}]}`。

**口径**（4 个 cost 端点共用）：
- `cost_yuan` = `sum(cost_estimate)` 实付（按渠道 price_snapshots 计费，免费/订阅渠道 = 0）
- `list_cost_yuan` = `sum(list_cost_estimate)` 官方标价（按 `model_registry.list_input_price/list_output_price` 估算；上界口径，不含缓存/时段折扣）
- `saved_yuan` = `list_cost_yuan − 标价已知行的实付合计` —— **只统计标价已知行**，标价未知（NULL）行不计入，避免把节省算成负数
- `list_known_requests / request_count` = 标价覆盖率，覆盖率低时节省数字偏保守

同款端点：`/api/usage/cost-by-group`（NULL group_id 归 `(精确路由)`）、
`/api/usage/cost-by-user`（NULL caller_id 归 `(未鉴权/legacy)`）、
`/api/usage/cost-trend`（按天升序，画图用）。响应结构一致（分组键不同）。

### GET /dashboard/api/promotions

优惠情报列表（默认过滤 `flagged=1` 低置信度条目）：

```bash
# 只看可信条目
curl http://localhost:18080/dashboard/api/promotions \
  -H "Authorization: Bearer $AIMC_DASHBOARD_TOKEN"

# 调试：查全部（含 flagged）
curl 'http://localhost:18080/dashboard/api/promotions?include_flagged=true' \
  -H "Authorization: Bearer $AIMC_DASHBOARD_TOKEN"
```

返回字段含 `url`（采集源页面链接），前端渲染为"查看原文"链接。
按 `(provider, title)` GROUP BY 去重，每个活动只显示最新一条（2026-08-21 起）。

### GET /dashboard/api/pending-review

待确认能力变更列表（`model_capabilities_log` WHERE `approved=0 AND source='ai_infer'`）：

```bash
curl http://localhost:18080/dashboard/api/pending-review \
  -H "Authorization: Bearer $AIMC_DASHBOARD_TOKEN"
```

返回字段含 `display_name`（来自 `model_registry`，方便用户判断）和 `field_changed`（前端映射为中文标签：create→新模型入库、tier→档位调整、metadata→元信息变更等）。

### GET /dashboard/api/sources（V4.8.3）

采集源列表（合并内存定义 + DB 状态）：

```bash
curl http://localhost:18080/dashboard/api/sources \
  -H "Authorization: Bearer $AIMC_DASHBOARD_TOKEN"
```

返回 `{count, sources: [{provider, source_type, url, poll_interval, status, last_check_at, error_count, consecutive_no_change, enabled, api_endpoint_configured}]}`。

### POST /dashboard/api/sources/{provider}/toggle（V4.8.3）

启用/禁用该 provider 的所有源（DB `status` 在 `disabled` / `active` 间切换，
scheduler 对 `disabled` 源跳过采集）：

```bash
curl -X POST http://localhost:18080/dashboard/api/sources/deepseek/toggle \
  -H "Authorization: Bearer $AIMC_DASHBOARD_TOKEN"
```

返回 `{"status":"ok","provider","new_status","toggled"}`（`toggled` = 本次切换的源数，
取决于 DB 中已有行数）。未知 provider 返回 404。

### POST /dashboard/api/sources/{provider}/interval（V4.8.3）

调整该 provider 所有源的轮询间隔（写入 DB `intel_sources.poll_interval`，
**重启后生效**——实际调度间隔在启动时从内存 source 定义读取）：

```bash
curl -X POST 'http://localhost:18080/dashboard/api/sources/deepseek/interval?interval=3600' \
  -H "Authorization: Bearer $AIMC_DASHBOARD_TOKEN"
```

`interval` 取值 60~604800 秒。

### POST /dashboard/api/sources/run-now

立即触发指定 provider 的采集（后台 fire-and-forget，接口立即返回）：

```bash
curl -X POST 'http://localhost:18080/dashboard/api/sources/run-now?provider=deepseek' \
  -H "Authorization: Bearer $AIMC_DASHBOARD_TOKEN"
# {"status":"started","provider":"deepseek","count":4}
```

未知 provider 返回 400。

### GET /dashboard/api/cooldown（V4.8.7）

渠道冷却状态快照 — 让用户看到哪些 account 被冷却了、剩余多少秒：

```bash
curl http://localhost:18080/dashboard/api/cooldown \
  -H "Authorization: Bearer $AIMC_DASHBOARD_TOKEN"
```

返回数组，每项含 `account_id` / `channel_name` / `account_name` / `count`（连续失败次数）/ `cooldown_until`（Unix 时间戳）/ `remaining_seconds`（剩余冷却秒数，1 位小数）/ `in_cooldown`（布尔）。无冷却状态时返回空数组。

### X-AIMC-Failed-Channels 响应头（V4.8.7 + V4.9 扩展）

当组路由（`tier:xxx`）重试所有渠道都失败时，最终 4xx/5xx 响应会注入：
- **响应头** `X-AIMC-Failed-Channels`: JSON 数组，每项含 `{channel, account, account_id, status, error_type, error_code, error_msg, needs_human}`
- **响应体** `error.failed_channels`: 同上数据，方便客户端解析展示

V4.9 扩展字段：
- `error_type`: 8 种 ErrorCategory 之一（`quota_exhausted` / `auth_failed` / `rate_limited` / `model_unsupported` / `network_transient` / `upstream_5xx` / `client_error` / `unknown`）
- `error_code`: 上游 `error.code`（如 `"1113"` / `"insufficient_quota"`）
- `error_msg`: 上游 `error.message`（截断 200 字符）
- `needs_human`: 布尔，`true` 表示该失败需人工干预（余额不足 / Key 失效 / 模型下架）

### X-AIMC-Last-Error-Type / Last-Error-Code 响应头（V4.9 新增）

最后一次失败的 `ErrorCategory` 和上游 `error.code`，**客户端无需 parse JSON** 即可判别错误类型。

### Retry-After: 3600（V4.9 条件触发）

当最后一次失败 `needs_human=true` 时附加，提示客户端**不要立即重试**，而是去叫人（Dashboard "🔴 待处理" tab / Bark 飞书告警）。

---

### 🔴 待处理 tab API（V4.9 P5）

V4.9 在 Dashboard 新增 5 个端点，让用户在「🔴 待处理 (N)」tab 一眼看到需要人工干预的账号：

#### GET /dashboard/api/pending-summary

聚合 `needs_human_quota` / `needs_human_auth` / `needs_human_model` / `cooldown_degraded` / `manual_disabled` 5 类，每类含 `count` / `severity` / `label` / `anchor` / `examples`（前 3 条示例）：

**V6.3.1 起支持 `?exclude_transient=true`**（顶栏 badge 专用）：排除 `cooldown_degraded`（瞬时冷却，15-60s 自动恢复），badge 只计持久待处理项；排除的同时仍会在观察点落 `cooldown_events` 流水（见下）。

```bash
curl http://localhost:18080/dashboard/api/pending-summary \
  -H "Authorization: Bearer $AIMC_DASHBOARD_TOKEN"
```

```json
{
  "total": 3,
  "items": [
    {
      "category": "needs_human_quota",
      "count": 2,
      "severity": "danger",
      "label": "💰 余额不足",
      "anchor": "accounts-meta",
      "examples": [
        {"account_id": 5, "channel": "deepseek_official", "account_name": "ds_01",
         "error_msg": "余额不足或无可用资源包", "since": 1756099200.0}
      ]
    }
  ]
}
```

#### GET /dashboard/api/cooldown-events（V6.3.1 新增）

瞬时冷却事件流水：`/api/pending-summary` 观察到非零 `cooldown_degraded` 时落库（badge 30s + 运维页 60s 双观察者按 account 最近一条 `cooldown_until` 去重，同 episode 不重复；episode 中途刷新剩余时间则记新行）。查询参数 `hours`（默认 24）/ `limit`（默认 100）/ `account_id`（可选过滤）。

```bash
curl "http://localhost:18080/dashboard/api/cooldown-events?hours=24&limit=100" \
  -H "Authorization: Bearer $AIMC_DASHBOARD_TOKEN"
```

```json
{
  "total": 1,
  "items": [
    {
      "id": 12,
      "account_id": 5,
      "channel_name": "deepseek_official",
      "account_name": "ds_01",
      "error_type": "rate_limited",
      "error_code": "429",
      "error_msg": "rate limit exceeded",
      "cooldown_until": 1757136000.0,
      "remaining_seconds": 30.0,
      "created_at": "2026-09-06T10:00:00"
    }
  ]
}
```

运维页「24h 瞬时冷却记录」卡消费此端点（`app.js` 的 `loadCooldownEvents`）。

#### GET /dashboard/api/cooldown/needs-human

列出所有 `needs_human=true` 的 account 详情（弹窗详细列表）：

```bash
curl http://localhost:18080/dashboard/api/cooldown/needs-human \
  -H "Authorization: Bearer $AIMC_DASHBOARD_TOKEN"
```

返回 `{count, items: [{account_id, channel_name, account_name, provider, last_error_type, last_error_code, last_error_msg, first_failure_at, count, manual_disabled}]}`。

#### POST /dashboard/api/cooldown/{account_id}/ack-recover

人工确认账号问题已解决 → `mark_success` + 清 DB `last_error_*` + **立即触发探活**（异步 `triggered_by="recovery_check"`）：

```bash
curl -X POST http://localhost:18080/dashboard/api/cooldown/5/ack-recover \
  -H "Authorization: Bearer $AIMC_DASHBOARD_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"note": "已充值，确认余额"}'
```

#### POST /dashboard/api/accounts/{account_id}/manual-disable

人工禁用 account（路由永久排除，不进 cooldown 也不主动探活），DB `accounts.status='manual_disabled'`：

```bash
curl -X POST http://localhost:18080/dashboard/api/accounts/5/manual-disable \
  -H "Authorization: Bearer $AIMC_DASHBOARD_TOKEN"
```

#### POST /dashboard/api/accounts/{account_id}/manual-enable

解除人工禁用，恢复 `accounts.status='active'`：

```bash
curl -X POST http://localhost:18080/dashboard/api/accounts/5/manual-enable \
  -H "Authorization: Bearer $AIMC_DASHBOARD_TOKEN"
```

---

### V4.9.1 探活防护（intelligence/channel_health.py）

V4.9.1 在 V4.9 基础上加 3 层防护，避免「雪崩」和「资源泄漏」（吸取 Playwright 采集进程 OOM 教训）：

| 防护层 | 实现 | 防止 |
|---|---|---|
| 共享 httpx client | 模块级 `_PROBE_CLIENT` 单例，`httpx.Limits(max_connections=20)` | 每 60s 频繁创建/销毁 client + 连接池爆炸 |
| job hard timeout | `asyncio.wait_for(..., timeout=60)` + `max_batch=50` | 网络全挂时积压几千个待探活 |
| 日志 retention | `account_health_log_cleanup` job（凌晨 3 点）删 7 天前记录 | 表无限增长（1 channel 每天 1440 条） |

**APScheduler pickle 约束**：job 回调函数必须能被 pickle（SQLAlchemyJobStore 持久化），**不能传 lambda**。新增模块级 wrapper `account_health_log_cleanup_task` 是这个原因。

**部署验证**：

```bash
# 1. 所有 job 都注册成功 (看到 3 条新增)
grep 'Added job' /tmp/aimc.log | grep -E 'Channel 智能探活|Cooldown 过期清理|探活日志清理'
# 期望 3 条

# 2. scheduler 没因 pickle 失败静默挂掉
grep -i 'ValueError\|cannot be serialized' /tmp/aimc.log
# 期望空
```

---

## 错误响应格式

AIMC 网关错误（4xx/5xx）用 OpenAI 兼容格式：

```json
{
  "error": {
    "message": "No available channel for model: deepseek-v4-pro",
    "type": "service_unavailable",
    "code": null
  }
}
```

具体错误码：
- `401`: Invalid API key
- `429`: Quota exceeded (有 `retry-after` header) / upstream Token Plan 耗尽
- `500`: 上游错误 / AIMC 内部
- `503`: No available channel for model

## 内部数据结构

### `usage_logs` 行示例

```sql
SELECT model, input_tokens, output_tokens, status_code,
       cached_input_tokens, group_id, caller_id, created_at
FROM usage_logs ORDER BY id DESC LIMIT 5
```

| 字段 | 用途 |
|------|------|
| `channel_id` / `account_id` | 走哪个渠道/账号 |
| `caller_id` | 调用方 user id（V4.8；走全局 key 时 NULL）|
| `key_id` | 命中的 api_keys.id（V4.8.1；按 key label 下钻用，走全局 key 时 NULL）|
| `model` | 实际命中的 model（精确路由 = requested_model；组路由 = 实际命中）|
| `group_id` | tier:/scene: 路由时的组 ID（精确路由 NULL；`tier:xxx/model` 写法已归一化存 `tier:xxx`）|
| `input_tokens` / `output_tokens` | 真实 token 用量 |
| `cached_input_tokens` | cache 命中 token（OpenAI 风格，P1-8 起填）|
| `cache_read_input_tokens` / `cache_creation_input_tokens` | Anthropic 风格 cache 读/写 token |
| `latency_ms` | 网关总延迟 |
| `cost_estimate` | 实付估算费用（元，按渠道 price_snapshots 计费；免费/订阅渠道 = 0，价格未找到 = NULL）|
| `list_cost_estimate` | 标价估算费用（元，按 `model_registry` 官方标价；NULL = 标价未知。V6.0 Phase 2 起；与 `cost_estimate` 配对算节省，见 cost-* 端点口径）|
| `created_at` | 本地时间（2026-08-21 起写入本地时钟；之前 UTC，存量已迁移）|

### `price_snapshots` 行示例

```sql
SELECT model, input_price, output_price, cached_input_price, currency
FROM price_snapshots WHERE channel_id=3 LIMIT 10
```

| 字段 | 来源 |
|------|------|
| `input_price` / `output_price` | 阶段B 解析 SF pricing 网页的 53 行真实价 |
| `cached_input_price` | P0-3 follow-up hardcode 9 行（DeepSeek V3 等 cache 0）|
| `currency` | CNY（默认） |

### `model_change_suggestions` 行示例

```sql
SELECT id, model_id, change_type, suggested_value, confidence, status
FROM model_change_suggestions ORDER BY confidence DESC LIMIT 5
```

| 字段 | 含义 |
|------|------|
| `change_type` | tier_change / add_to_group / remove_from_group |
| `confidence` | 0-1（4 数据源加权） |
| `status` | pending / approved / rejected / applied |

## SDK 兼容性

AIMC 严格兼容 OpenAI Chat Completions 协议，所以以下 SDK 都直接能用：

```python
# Python
from openai import OpenAI
client = OpenAI(base_url="http://localhost:18080/v1", api_key="...")

# Node.js
import OpenAI from "openai";
const client = new OpenAI({baseURL: "...", apiKey: "..."});

# Go
# github.com/sashabaranov/go-openai
# cfg := openai.DefaultConfig(...)  // baseURL 改

# 任意 OpenAI 协议 SDK
```

## 流式响应

```python
stream = client.chat.completions.create(
    model="tier:flagship",
    messages=[{"role": "user", "content": "Hello!"}],
    stream=True,
)
for chunk in stream:
    print(chunk.choices[0].delta.content or "", end="")
```

AIMC 直接透传上游 SSE 流（不解析）。
