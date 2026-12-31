# SenseNova Decision（systemone）直通端点对接文档

> 对接方权威口径。更新：2026-12-31（接入上线；按平台文档 + 上游直探校准）。
> 设计来源：`transcript-corpus/sensenova-decision-plan.md`（§2.2/§2.3）。

## 端点

| 端点 | 格式 | 上游 |
|------|------|------|
| `POST /v1/systemone` | SenseNova SystemOne（非 OpenAI 格式） | `https://token.sensenova.cn/sensenova-decision/v1/systemone` |
| `POST /v1/decisions` | 同上（别名） | 同上 |

- 鉴权与 `/v1/chat/completions` 一致（`Authorization: Bearer <key>`，支持 `api_keys` 多用户 key +
  组白名单门禁；**白名单 key 默认拒绝** —— `sensenova-decision` 不属于任何组）。
- 渠道：独立渠道行 `sensenova_decision`（`provider=sensenova`，复用 `sensenova_official` 的同一批
  tokenplan 账号/key；`api_base=https://token.sensenova.cn/sensenova-decision/v1`）。
- 用量照常入 `usage_logs`（`model='sensenova-decision'`、`cost_estimate=0`、`output_tokens=0`）；
  `transcript_log_enabled` 时落 `request_transcripts`。
- **不要**用 `/v1/chat/completions` 调它（会返回 400 `use_systemone_endpoint`）。

## 请求

```json
{
  "model": "sensenova-decision",
  "state": "所有问题共享的上下文 (string | object | array)",
  "questions": {
    "<name>": {
      "type": "choice | score | noul | box",
      "instructions": "任务说明 (string | object | array | null, 可选)",
      "criteria": "见下 (choice/score 必填)"
    }
  },
  "assets": {
    "<id>": {"type": "image", "format": "png|jpg|jpeg", "data_base64": "<无 data URL 前缀>"}
  }
}
```

- `model`：固定 `sensenova-decision`（缺省自动补全；其他值 400）。
- `state`：**必填**（string / object / array）。缺 `state` 上游返 422。
- `questions`：非空对象；每个问题一个独立名字（响应按同名返回）。
- `questions.<name>.type`：`choice` / `score` / `noul` / `box` 四种；**`temporal_grounding` 云端不支持**
  （网关前置 400；上游也只返 `Invalid request.`）。
- `criteria` 规则（按 2026-12-31 上游直探校准，与官方文档有出入处以实测为准）：
  - `choice`：**对象** `{选项名: 判定条件}`，2–255 个选项；条件可为 string / object / array / `null`
    （`null` = 仅按选项名判断）。**数组形态上游 422**（文档说可用数组，实测不行），网关直接 400。
  - `score`：**数组** 2–10 个等级描述（字符串），按分值从低到高排列，下标即分值（0 起）。
  - `noul`：可选；若提供须为 `{true: ..., false: ...}` 且**两项均非空**（缺一上游 400）。
  - `box`：不需要 criteria；**必须恰好 1 张图**（多目标=多个 box 问题）。

### 图片（assets）

- 1–4 张静态 **PNG / JPEG**（`png`/`jpg`/`jpeg`；WebP/BMP/GIF 需先转换）；单张 ≤16 MiB；整个请求体 ≤32 MiB。
- 尺寸 1–8192 px、总像素 ≤33,554,432、长短边比 ≤200:1（**上游校验**，网关不做像素级校验）。
- 两种上传方式：
  1. **JSON**：`assets.<id>.data_base64` 为纯 base64（**不带** `data:image/...;base64,` 前缀），
     且必须给 `format`。
  2. **multipart/form-data**：第一个字段 `request` = 序列化后的 JSON（含 `model`/`state`/`questions`/`assets`），
     `assets.<id>.part` 填图片对应的文件字段名，随后为该文件字段（如 `-F 'image_0=@a.png'`）。
- 引用图片：`<asset:id>` 写在 `state` / `instructions` / `criteria` 里。
- **`SenseNova-Danger-Zone-Images: true` 请求头由网关自动补**（含 `assets` 或 `box` 问题时）。
  直连上游不带该头会 400：`Images are experimental. Send the header SenseNova-Danger-Zone-Images: true to use them.`

### 网关前置校验（不合法直接 400，不打上游）

`model` 非 `sensenova-decision` / 缺 `state` / `questions` 为空 / 非法题型 / `temporal_grounding` /
`choice` 选项数不在 2–255 或不是对象 / `score` 等级数不在 2–10 或不是字符串数组 /
`noul` criteria 不成对 / `box` 图片数 ≠ 1 / `assets` 超 1–4 张或格式非法 / `data_base64` 带前缀或非法 base64 /
单张超 16 MiB / 请求体超 32 MiB（413）。

## 响应

```json
{
  "model": "sensenova-decision",
  "answers": {
    "<name>": {
      "type": "choice",
      "choice": "logistics",
      "confidence": 0.9979,
      "probabilities": {"logistics": 0.9986, "refund": 0.0009, "other": 0.0005}
    }
  },
  "usage": {"input_tokens": 220, "output_tokens": 0}
}
```

| 题型 | 返回字段 | 说明 |
|---|---|---|
| `choice` | `choice` + `probabilities` + `confidence` | `choice` 为最高概率选项名（数组选项时为下标字符串）；`confidence = (最高概率 − 1/n) ÷ (1 − 1/n)` |
| `score` | `score` + `legend` + `probabilities` + `confidence` | `score` 为概率加权平均分（0 ~ n−1，可为小数）；`legend` 为等级说明映射 |
| `noul` | `noul` | 判断为真的概率 0–1（无 `confidence`） |
| `box` | `box{left,top,right,bottom}` + `confidence` + `confidence_type` | 归一化坐标（原点左上角）；`confidence` = 预测 IoU（可能为 null） |

- `usage.output_tokens` 决策请求恒为 0；`usage.input_tokens` 用于计量。
- 网关响应头：`X-AIMC-Actual-Model: sensenova-decision`、`X-AIMC-Actual-Channel: sensenova_decision`。

## 示例

### choice（意图识别 / 路由选择）

```bash
curl http://localhost:18080/v1/systemone \
  -H "Authorization: Bearer $AIMC_API_KEY" -H "Content-Type: application/json" \
  -d '{
    "model": "sensenova-decision",
    "state": [
      {"role": "user", "text": "上周买的耳机还没到。"},
      {"role": "assistant", "text": "您想了解配送进度，还是申请退款？"},
      {"role": "user", "text": "先帮我查一下到哪里了。"}
    ],
    "questions": {
      "intent": {
        "type": "choice",
        "instructions": "结合前文判断用户最后一轮的意图。",
        "criteria": {
          "logistics": "查询物流进度",
          "refund": "申请退款",
          "other": "其他诉求或意图不明"
        }
      }
    }
  }'
```

### score（质量评分）

```bash
curl http://localhost:18080/v1/systemone \
  -H "Authorization: Bearer $AIMC_API_KEY" -H "Content-Type: application/json" \
  -d '{
    "model": "sensenova-decision",
    "state": "光合作用是植物利用光能，通过叶绿体将二氧化碳和水转化为有机物并释放氧气的过程。",
    "questions": {
      "quality": {
        "type": "score",
        "instructions": "评估这段关于光合作用的回答质量",
        "criteria": ["完全错误", "基本不准确", "基本正确但偏简略", "准确且完整"]
      }
    }
  }'
```

### noul（条件判断）

```bash
curl http://localhost:18080/v1/systemone \
  -H "Authorization: Bearer $AIMC_API_KEY" -H "Content-Type: application/json" \
  -d '{
    "model": "sensenova-decision",
    "state": "会议通知：原定于周三上午十点的产品评审会改到周四下午三点，会议室不变。\n待核对的陈述：产品评审会的会议室发生了变更。",
    "questions": {
      "supported": {
        "type": "noul",
        "instructions": "仅根据会议通知，判断待核对的陈述是否成立。",
        "criteria": {
          "true": "通知中的信息足以支持该陈述。",
          "false": "陈述与通知矛盾，或通知中的信息不足以支持该陈述。"
        }
      }
    }
  }'
```

### box（单图定位，JSON base64）

```bash
curl http://localhost:18080/v1/systemone \
  -H "Authorization: Bearer $AIMC_API_KEY" -H "Content-Type: application/json" \
  -d "{
    \"model\": \"sensenova-decision\",
    \"state\": \"Look at <asset:img_0>\",
    \"assets\": {\"img_0\": {\"type\": \"image\", \"format\": \"png\", \"data_base64\": \"$(base64 -w0 photo.png)\"}},
    \"questions\": {
      \"red_square\": {\"type\": \"box\", \"instructions\": \"图中的红色方块\"}
    }
  }"
```

### box（multipart 上传）

```bash
curl http://localhost:18080/v1/systemone \
  -H "Authorization: Bearer $AIMC_API_KEY" \
  -F 'request={"model":"sensenova-decision","state":"Look at <asset:img_0>","assets":{"img_0":{"type":"image","format":"png","part":"image_0"}},"questions":{"red_square":{"type":"box","instructions":"图中的红色方块"}}};type=application/json' \
  -F 'image_0=@photo.png'
```

## 错误与重试语义

| 场景 | 网关行为 |
|---|---|
| 网关校验失败 | 400 `{"error": {"message", "type": "invalid_request_error"}}`，不打上游 |
| 请求体 >32 MiB | 413 `code=payload_too_large` |
| Content-Type 非 json / multipart | 415 `code=unsupported_media_type` |
| key 无权限（组白名单） | 403 `code=key_group_not_allowed` |
| 上游 4xx（400/422 等） | **原样透传**上游错误体（`{"detail": {...}}` / `{"detail": [...]}`），不冷却、不换账号 |
| 上游 429 / 5xx | 换下一个账号重试（同渠道多账号）；全失败回放最后一次上游响应（429/5xx） |
| 网络超时 / 连接失败 | 504 / 502（冷却该账号 15s 后自愈） |
| 无可用账号 | 503 `service_unavailable` |

- 冷却复用 `error_classifier` + `cooldown_manager`（账号级；与 `sensenova_official` 是独立账号行，
  **共享 tokenplan 积分池但冷却状态不互通**——决策端点 429 不会冷却 chat 账号，反之亦然）。
- 超时：默认 `request_timeout=120s`（实测 choice ~0.2s、带图 box ~1.2s，余量充足）。

## 计费与共享池注意

- 走 **tokenplan** 积分池，与 `sensenova-6.9-flash` 等共享通用积分（5h / 周双窗口）。
  决策调用多了会挤占现有 sensenova 流量配额；`usage_logs` 里 `model='sensenova-decision'` 可单独统计。
- `cost_estimate=0`（订阅/积分制边际成本），`list_cost_estimate=NULL`（registry 未设官方标价）。

## 维护注意（勿删/勿入组）

- **不进任何 `tier:*` / `scene:*` 组**：`gateway/group_rules.py` 的 `NON_CHAT_KW` 已含 `decision`
  （`is_chat_model('sensenova-decision') = False`），看板候选/待补价盘点/intel 同步都排除它。
- `model_registry` 行（`modality=multimodal`、`status=active`）与 `price_snapshots` 0/0 行由
  `db/migrations/2026_12_31_v6x_sensenova_decision.py` 建；**勿因"不在任何组"清理这两行**（迁移幂等可补回）。
- `channels.sensenova_decision.api_base` **必须显式设置为决策 base URL**：`_resolve_effective_base_url`
  对 `provider=sensenova` 且 `api_base` 为空的行会用 `SENSENOVA_BASE_URL` env 覆盖 base_url，
  而决策路径是 `/sensenova-decision/v1` 不是 `/v1`。
- 上游 `/v1/models` 列表里也列着 `sensenova-decision`（但 `/v1/chat/completions` 对它 404），
  靠 `NON_CHAT_KW` + `model_sync` 非聊天守卫防止被自动同步成 chat 候选。
- 云端**不支持视频输入 / 视频时序定位**（`temporal_grounding` 仅开源版）。
- **全新安装**：初始化配置页有「商汤日日新 · Decision 决策端点」卡片（`channels_catalog.py`，渠道 `sensenova_decision`，
  复用同一枚 TokenPlan key；试 key 走 sensenova `/v1/models`，因决策 base_url 的 `/models` 上游 404）；
  存量部署用迁移脚本建行。
