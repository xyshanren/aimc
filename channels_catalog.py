"""渠道目录 (单一事实源)

被两处消费:
1. scripts/manual_import.py — .env 引导导入 (读 key/name/provider/base_url/
   priority/env_var/qpm/prices, 其余键忽略)
2. dashboard/onboarding.py — 看板「初始化配置」页 (额外读 onboarding 元数据:
   分类/文案/注册链接/控制台链接)

⚠️ 价格行单位 = 元/百万 tokens; 第 6 个元素 = cached_input_price (可选)。
   model 命名: 无 "/" 的短名必须已 normalize_model_id 归一化 (小写);
   聚合平台 raw 名 (含命名空间 e.g. "deepseek-ai/DeepSeek-V4.1-Flash") 原样直录。
"""

import os

# ============================================================
# 模型注册表元数据 (db/seed_default.py 消费, 2026-10-14)
#
# 初始化时按此建 model_registry 行 + 自动入默认组:
#   T0→tier:flagship  T1→tier:strong  T2→tier:balanced  T3/T4→tier:light
#   multimodal/vision 仅 T0/T1 额外入 tier:vision (T2+ 不额外入视觉组; vision-light 2026-12-22 淘汰)
# 与生产策展对齐的三个精细控制 (2026-10-15):
#   specialized: "tier:xxx" — 特化模型只进该组 (当前无特化组; glm-4.6v-flash
#     随 vision-light 淘汰改为 auto_group=False); 泛用 capabilities 含 'code' 不作为入组信号
#   auto_group: False — registry 保留行但不入任何组 (生产策展移出组的
#     模型, 如 deepseek-v3/qwen2.5-72b, 仅直接路由)
#   group_priorities: {组: priority} — 入组时用生产的精确优先级,
#     缺失的组回落 max+5 递增
# 生图/暂不入组模型不列在此处 (仅价格行存在, 不建 registry)。
#
# RAW_ALIASES: 聚合平台 raw 价格行名 -> 规范 registry 名
# (price_snapshots.model 存 raw 名, registry/model_groups 用规范名,
#  与生产 modelscope 双行并存形态一致)
# ============================================================

MODEL_REGISTRY = {
    # --- deepseek 系 ---
    "deepseek-v4-pro": {
        # 2026-11-30 官方公告: 版本升级 DeepSeek-V4-Pro-0813, 模型 ID 不变
        # 2026-12-05 用户确认: 文本模型 (catalog 曾误标 multimodal, 生产 text 为准)
        "tier": "T0", "family": "deepseek", "modality": "text",
        "capabilities": ["reasoning", "code", "math", "long_context"],
        "context_length": 1048576,
        "group_priorities": {"tier:flagship": 110},
    },
    "deepseek-flash": {
        # 2026-11-30 官方公告: 版本升级 DeepSeek-V4.1-Flash-1017, 模型 ID 不变
        # (旧 deepseek-v4-flash 调用兼容但已下线, 由 Flash 按 Flash 价服务)
        "tier": "T0", "family": "deepseek", "modality": "multimodal",
        "capabilities": ["reasoning", "code", "math", "long_context"],
        "context_length": 1048576,
        "group_priorities": {"tier:flagship": 100, "tier:vision": 120},
    },
    "deepseek-v4-flash": {
        # 2026-10-15 对齐生产: 非多模态(用户确认); V4.1-Flash(deepseek-flash) 已替代,
        # deprecated = 种子时建 registry 行但不入组, 直接路由仍走 sensenova 价行
        "tier": "T1", "family": "deepseek", "modality": "text", "status": "deprecated",
        "capabilities": ["reasoning", "code", "long_context"],
        "context_length": 1048576,
    },
    "deepseek-v3": {
        # 2026-10-15 对齐生产: T1 -> T2 (上一代模型); 生产策展已移出全部组
        # (registry 保留行仅直接路由), 种子 auto_group=False 同形态
        "tier": "T2", "family": "deepseek", "modality": "text",
        "auto_group": False,
        "capabilities": ["reasoning", "code", "math"],
        "context_length": 131072,
    },
    # --- glm 系 ---
    "glm-5.2": {
        "tier": "T1", "family": "glm", "modality": "text",
        "capabilities": ["reasoning", "code", "long_context"],
        "context_length": 1048576,
        "group_priorities": {"tier:strong": 108},
    },
    "glm-5.3": {
        # 2026-10-15 对齐生产: T1 -> T0 (智谱当前旗舰, 生产 flagship 成员)
        # 2026-11-30: GLM-5.4 上新为旗舰 (官方 11-26 换血), 5.3 降 T1/strong
        "tier": "T1", "family": "glm", "modality": "text",
        "capabilities": ["reasoning", "code", "long_context"],
        "context_length": 1048576,
        "group_priorities": {"tier:strong": 108},
    },
    "glm-5.4": {
        # 2026-11-30 上新: 智谱新旗舰 (Loop Transformer, 视觉理解, 1M ctx,
        # 128K 输出)。coding plan 全档开放; API 按量价官方未列, 价行 0 元订阅口径。
        # multimodal (视觉) → vision 组; T0 旗舰入 flagship
        "tier": "T0", "family": "glm", "modality": "multimodal",
        "capabilities": ["reasoning", "code", "long_context", "vision"],
        "context_length": 1048576,
        "group_priorities": {"tier:flagship": 100, "tier:vision": 90},
    },
    "glm-5.3-flash": {
        # 2026-10-15 二次校准 (用户拍板): T2 -> T1 — 5.3 系新一代不应低于
        # glm-5.2 的 T1; 生产同步修改。多模态入 tier:vision(100) + strong(120)
        "tier": "T1", "family": "glm", "modality": "multimodal",
        "capabilities": ["general", "code"],
        "context_length": 1048576,
        "group_priorities": {"tier:strong": 120, "tier:vision": 100},
    },
    # --- kimi 系 ---
    "kimi-k3": {
        # 2026-10-15 对齐生产: multimodal -> text (生产策展结论; 慢, 不入 vision 组)
        # 2026-11-30 官方文档: K3 系均原生多模态 (文/图/视频输入) — 5.4 同款判断,
        # kimi-k3 升 multimodal 入 vision; 生产策展若不认可再把 modality 改回
        "tier": "T0", "family": "kimi", "modality": "multimodal",
        "capabilities": ["reasoning", "code", "long_context", "vision"],
        "context_length": 1048576,
        "group_priorities": {"tier:flagship": 105, "tier:vision": 110},
    },
    "kimi-k3.1-pro": {
        # 2026-11-30 上新: K3.1 系首个模型 (3T 参数旗舰, 视觉理解, 1M ctx,
        # reasoning_effort low/high/max 默认 max); 官方价 13/68, 缓存命中 1.3
        "tier": "T0", "family": "kimi", "modality": "multimodal",
        "capabilities": ["reasoning", "code", "long_context", "vision"],
        "context_length": 1048576,
        "group_priorities": {"tier:flagship": 103, "tier:vision": 105},
    },
    "kimi-k3.1-pro-highspeed": {
        # 2026-11-30 上新: K3.1 Pro 高速版 (约 2-3× 输出速度, 同价 2×);
        # 官方价 26/136, 缓存命中 1.3
        "tier": "T0", "family": "kimi", "modality": "multimodal",
        "capabilities": ["reasoning", "code", "long_context", "vision"],
        "context_length": 1048576,
        "group_priorities": {"tier:flagship": 106, "tier:vision": 106},
    },
    "moonshot-v1-128k": {
        # 2026-11-30 官方定价页: moonshot-v1 全系已列 retired — registry 保留
        # (存量价行直接路由), 不再入组
        "tier": "T1", "family": "kimi", "modality": "text",
        "status": "deprecated",
        "capabilities": ["general", "long_context"],
        "context_length": 131072,
    },
    "moonshot-v1-32k": {
        "tier": "T2", "family": "kimi", "modality": "text",
        "status": "deprecated",
        "capabilities": ["general"],
        "context_length": 32768,
    },
    # --- minimax 系 ---
    "minimax-m3": {
        # 2026-12-22 MiniMax M3 订阅下线 (2027-01-27 正式下线, 已提前退役):
        # registry 保留行 (deprecated → 不入组/仅历史直连记录), balanced 由 qwen3.8-27b 补位
        "tier": "T2", "family": "minimax", "modality": "multimodal",
        "status": "deprecated",
        "capabilities": ["reasoning", "code", "long_context"],
        "context_length": 1048576,
    },
    "minimax-m3.1-flash": {
        # 2026-10-19 GA (用户拍板): 去 preview 后缀正式发布 (早期 Space Bunny 匿名灰度),
        # tier T1 不变; vision(90) → strong(100) 首位, 待用一段再评估升组
        "tier": "T1", "family": "minimax", "modality": "multimodal",
        "capabilities": ["general", "code", "long_context"],
        "context_length": 1048576,
        "group_priorities": {"tier:strong": 100},
    },
    # --- stepfun / qwen / sensenova ---
    "step-5-preview": {
        "tier": "T0", "family": "stepfun", "modality": "multimodal",
        "capabilities": ["reasoning", "code", "long_context"],
        "context_length": 1048576,
    },
    "step-3.5-flash": {
        "tier": "T3", "family": "stepfun", "modality": "text",
        "capabilities": ["general"],
        "context_length": 131072,
    },
    "qwen2.5-72b": {
        # 生产策展: 不入任何组 (registry 保留行仅直接路由)
        "tier": "T2", "family": "qwen", "modality": "text",
        "auto_group": False,
        "capabilities": ["reasoning", "code", "math"],
        "context_length": 131072,
    },
    # --- 2026-10-15 对齐生产新增 (代码模型 / tier:light 供给, 生产 registry 同名同档) ---
    # 两个代码模型原只进 tier:code; 该组 2026-12-09 退役 (生产全历史 69 次调用,
    # 止于 2026-09-12) → registry 保留行 + 价行仅直接路由, 不入任何组
    "kimi-k2.7-code": {
        "tier": "T1", "family": "kimi", "modality": "text",
        "auto_group": False,
        # code_specialized 现仅描述性标签 (无组再要求该能力; 与生产 registry 保持一致)
        "capabilities": ["code", "code_specialized"],
        "context_length": 262144,
    },
    "qwen3-coder-30b-a3b-instruct": {
        "tier": "T3", "family": "qwen", "modality": "text",
        "auto_group": False,
        "capabilities": ["code", "code_specialized"],
        "context_length": 262144,
    },
    "qwen3-8b": {
        "tier": "T4", "family": "qwen", "modality": "text",
        "capabilities": ["general"],
        "context_length": 131072,
        "group_priorities": {"tier:light": 100},
    },
    "qwen3.5-4b": {
        "tier": "T4", "family": "qwen", "modality": "text",
        "capabilities": ["general"],
        "context_length": 262144,
        "group_priorities": {"tier:light": 110},
    },
    "qwen3.8-27b": {
        # 2026-12-22: MiniMax M3 订阅下线 → tier:balanced 补位; modelscope 0 元供给
        # 实测 (2026-12-22) /v1/models 在架 + 推理 200 + JSON 合规; 原生 262K ctx
        "tier": "T2", "family": "qwen", "modality": "text",
        "capabilities": ["general"],
        "context_length": 262144,
        "group_priorities": {"tier:balanced": 110},
    },
    "glm-4.7-flash": {
        "tier": "T3", "family": "glm", "modality": "text",
        "capabilities": ["general"],
        "context_length": 131072,
        "group_priorities": {"tier:light": 130},
    },
    "glm-4.6v-flash": {
        # 2026-12-22: tier:vision-light 淘汰后不再入组 (原 specialized=tier:vision-light);
        # registry/价行保留仅精确直连
        "tier": "T3", "family": "glm", "modality": "vision",
        "auto_group": False,
        "capabilities": ["general"],
        "context_length": 131072,
    },
    "sensenova-6.8-flash-lite": {
        "tier": "T2", "family": "sensenova", "modality": "multimodal",
        "capabilities": ["general"],
        "context_length": 131072,
        "group_priorities": {"tier:balanced": 100},
    },
    # 2026-12-18 官方换代: sensenova-6.9-flash 上线日日新 Token Plan, 6.8-flash
    # 2026-12-28 下线 (下线前兼容路由重定向到 6.9-flash) → 6.9-flash 顶替其组位次。
    # 规格 = 上游 /v1/models 实测: 输入 text+image, context 1,048,576, max_output 393,216
    # 2026-12-18 用户拍板: T1 (新一代旗舰性能; 原误改到 6.8-flash-lite 的 T1 已恢复 T2)。
    # T1 多模态 → tier:strong + tier:vision, 排队尾 (max+5, 不抢现有成员位次)
    "sensenova-6.9-flash": {
        "tier": "T1", "family": "sensenova", "modality": "multimodal",
        "capabilities": ["general"],
        "context_length": 1048576,
        "group_priorities": {"tier:strong": 125, "tier:vision": 125},
    },
    # 2026-12-31: 移除 sensenova-u1.6-lite — 上游 /v1/models 仍列但调用 404 model not
    # found (幽灵条目); 价行同步移除, 新初始化不再建死行 (生产已下线 ps 224)。
    # 2026-12-31: sensenova-decision (决策模型, POST /v1/systemone 专用协议, 非 chat) —
    # 只建 registry 行, auto_group=False 不进任何组 (is_chat_model 也已排除 decision)
    "sensenova-decision": {
        "tier": "T2", "family": "sensenova", "modality": "multimodal",
        "capabilities": ["decision", "vision"],
        "auto_group": False,
    },
}

RAW_ALIASES = {
    # modelscope (raw 价格行名 -> 规范名)
    # 2026-10-19: 上游把 DeepSeek-V4.1-Flash / DeepSeek-V4-Pro 两个 raw id 都轮换
    # 退役 (直连实证 400 "Model id : ... , has no provider supported"), 现役 id =
    # V4.1-Flash-1017 (对应 V4.1-Flash-1017 版本, 2026-10-17) / V4-Pro-0813
    "deepseek-ai/DeepSeek-V4.1-Flash-1017": "deepseek-flash",
    "deepseek-ai/DeepSeek-V4-Pro-0813": "deepseek-v4-pro",
    "ZhipuAI/GLM-5.2": "glm-5.2",
    # 2026-12-30: 移除 ZhipuAI/GLM-4.7-Flash (2026-12-19 接入, 但 /v1/models 虽在架,
    # 实测全部 429 code 1302/insufficient balance 从未成功 200, 生产历史 5 次全失败
    # → 无效候选清理; glm-4.7-flash 仍由 glm_bigmodel 供给)
    # 2026-12-27: GLM-5.3-Flash 上游恢复 200 (直探实证), 重新接入 0 元供给
    "ZhipuAI/GLM-5.3-Flash": "glm-5.3-flash",
    # 2026-12-22: tier:balanced 补位 (MiniMax M3 退役) — 实测在架 200
    "Qwen/Qwen3.8-27B": "qwen3.8-27b",
    # siliconflow
    "deepseek-ai/DeepSeek-V3": "deepseek-v3",
    "Qwen/Qwen2.5-72B-Instruct": "qwen2.5-72b",
    "zai-org/GLM-5.3": "glm-5.3",
    "zai-org/GLM-5.3-Flash": "glm-5.3-flash",
    "zai-org/GLM-5.2": "glm-5.2",
    # 2026-10-15: 代码模型 / tier:light 供给 (raw 名与生产 ch3 价行一致)
    "moonshotai/Kimi-K2.7-Code": "kimi-k2.7-code",
    "Qwen/Qwen3-Coder-30B-A3B-Instruct": "qwen3-coder-30b-a3b-instruct",
    "Qwen/Qwen3-8B": "qwen3-8b",
    "Qwen/Qwen3.5-4B": "qwen3.5-4b",
}

# ============================================================
# Onboarding 元数据约定 (dashboard/onboarding.py 消费):
#   category: free | paid | subscription  — 页面分区
#   display / tagline / description          — 卡片文案
#   register_url                             — 注册入口 (个人邀请链接须注明)
#   key_console_url                          — API key 控制台
#   setup_note: 可选, 配置额外要求 (如 minimax 必须填 base_url)
#   invite: 注册链接是维护者邀请链接时写简短说明
#   invite_code: 可选, 注册页不自动带出需手填的邀请码 (卡片展示+复制)
#   poster: 可选, 营销活动海报 URL (卡片展示, 点击弹层放大)
# ============================================================

CHANNELS = [
    # ========== 免费渠道 (推荐先配) ==========
    {
        "key": "sensenova",
        "name": "sensenova_official",
        "provider": "sensenova",
        "base_url": os.getenv("SENSENOVA_BASE_URL", "https://token.sensenova.cn/v1"),
        "priority": 5,
        "env_var": "SENSENOVA_API_KEY",
        "qpm": 30,
        "onboarding": {
            "category": "free",
            "display": "商汤日日新 SenseNova",
            "tagline": "官方公测期免费调用",
            "description": (
                "TokenPlan 官方页面明确「公测期完全免费开放」：公测期免费调用主力模型。"
                "2026-10-27 起 Flash-Lite 消费返赠活动下线，积分池双轨：通用积分池滚动 "
                "5 小时窗口 120,000 积分 + 周窗口 1,200,000 积分（额度翻倍）；"
                "Flash-Lite 专属池 60,000/5h + 600,000/周。共享吞吐限流，高峰期可能 "
                "429 — AIMC 会自动冷却重试，无需人工处理。"
                "可用模型: sensenova-6.9-flash / sensenova-6.8-flash-lite / "
                "deepseek-flash / glm-5.3（kimi-k3 上游仍可调用，但已不在官方文档）。"
            ),
            "register_url": "https://platform.sensenova.cn/console/keys",
            "key_console_url": "https://platform.sensenova.cn/console/keys",
            "invite": None,
        },
        "prices": [
            # 2026-11-30 对齐生产价行 (生产 11 月已换代): u1.6-lite 上新, glm-5.3
            # 顶替 glm-5.2; glm-5.2/deepseek-v4.1 已不在上游列表
            # 2026-12-18 官方换代: 6.9-flash 顶替 6.8-flash (官方 2026-12-28 下线,
            # 下线前旧名请求由上游兼容路由到 6.9-flash) — 新库只建 6.9 价行
            # 2026-12-31 清理死行 (上游实测 404/400): u1.5-fast / u1.5-lite /
            # u1.6-lite 均 404 model not found; deepseek-v4-flash 400 model
            # unavailable (生产 ps 12 已 effective_to=2026-09-28)。
            # kimi-k3: 已不在官方文档模型总览, 但上游 /v1/models 仍列且实测 200 —
            # 价行保留 (生产 ps 125 保留), 旗舰成员已软删。
            ("sensenova-6.8-flash-lite", "normal", "全天", 0.0, 0.0),
            ("sensenova-6.9-flash", "normal", "全天", 0.0, 0.0),
            ("deepseek-flash", "normal", "全天", 0.0, 0.0),
            ("glm-5.3", "normal", "全天", 0.0, 0.0),
            ("kimi-k3", "normal", "全天", 0.0, 0.0),
        ],
    },
    {
        # 2026-12-31: SenseNova Decision 决策端点 (POST /v1/systemone) — 独立渠道行
        # (api_base 不同: /sensenova-decision/v1), 复用同一枚 TokenPlan key。
        # test_base_url: 初始化页「试 key」走 GET /models, 而决策 base_url 的 /models
        # 上游 404 (直探实证) → 用 sensenova 的 /v1/models 校验同一枚 key。
        "key": "sensenova_decision",
        "name": "sensenova_decision",
        "provider": "sensenova",
        "base_url": "https://token.sensenova.cn/sensenova-decision/v1",
        "test_base_url": "https://token.sensenova.cn/v1",
        "priority": 5,
        "billing_mode": "subscription",
        "env_var": "SENSENOVA_API_KEY",
        "qpm": 30,
        "onboarding": {
            "category": "free",
            "display": "商汤日日新 · Decision 决策端点",
            "tagline": "复用 SenseNova TokenPlan key 的决策模型（/v1/systemone）",
            "description": (
                "SenseNova Decision 是商汤日日新的轻量级多模态决策模型，只走独立决策协议 "
                "POST /v1/systemone（choice / score / noul / box 四种题型），不参与 chat 路由。"
                "复用上面 sensenova_official 卡片同一枚 TokenPlan key（同一积分池）；"
                "建好后即可调用网关 /v1/systemone（无需重启，路由缓存约 60s 自动刷新）。"
            ),
            "register_url": "https://platform.sensenova.cn/console/keys",
            "key_console_url": "https://platform.sensenova.cn/console/keys",
            "invite": None,
        },
        "prices": [
            ("sensenova-decision", "normal", "全天", 0.0, 0.0),
        ],
    },
    {
        "key": "modelscope",
        "name": "modelscope_inference",
        "provider": "modelscope",
        "base_url": os.getenv("MODELSCOPE_BASE_URL", "https://api-inference.modelscope.cn/v1"),
        "priority": 10,
        "env_var": "MODELSCOPE_API_KEY",
        "qpm": 30,
        "onboarding": {
            "category": "free",
            "display": "魔搭 ModelScope API-Inference",
            "tagline": "注册领魔粒, 免费调大参数模型",
            "description": (
                "魔搭社区的免费推理服务：注册并绑定阿里云账号后，用全站激励积分"
                "「魔粒」免费调用 DeepSeek-V4.1-Flash-1017 / GLM-5.3-Flash / Qwen3.8-27B 等"
                "大参数模型；登录、做社区任务可继续获得魔粒。免费额度动态调整、"
                "超额自动限流（AIMC 冷却自愈），可用模型以官网当日列表为准。"
            ),
            "register_url": "https://www.modelscope.cn/register?inviteCode=守一&invitorName=shouyi01",
            # 注册页不回填 URL 里的邀请码, 需要手动填 — invite_code 供卡片展示+复制
            "invite_code": "守一",
            "key_console_url": "https://modelscope.cn/my/myaccesstoken",
            "invite": "注册时若未自动填入邀请码, 请手动填写上方邀请码; 此为维护者邀请链接, 注册成功会给维护者少量魔粒奖励, 不影响你的额度",
            "setup_note": "需要绑定阿里云账号（免费推理由阿里云提供算力）",
        },
        "prices": [
            # 2026-10-19: DeepSeek 两个旧 raw id 上游均已退役 (400 no provider
            # supported), 轮换到现役 id (V4.1-Flash-1017 / V4-Pro-0813)
            ("deepseek-ai/DeepSeek-V4.1-Flash-1017", "normal", "全天", 0.0, 0.0),
            ("deepseek-ai/DeepSeek-V4-Pro-0813", "normal", "全天", 0.0, 0.0),
            ("ZhipuAI/GLM-5.2", "normal", "全天", 0.0, 0.0),
            # 2026-12-30: 移除 ZhipuAI/GLM-4.7-Flash (接入后实测全 429/never 200, 无效候选清理)
            # 2026-12-27: 上游恢复 200 (直探实证) — 恢复 0 元供给
            ("ZhipuAI/GLM-5.3-Flash", "normal", "全天", 0.0, 0.0),
            # 2026-12-22: tier:balanced 补位 (MiniMax M3 退役) — 实测在架 200 + JSON 合规
            ("Qwen/Qwen3.8-27B", "normal", "全天", 0.0, 0.0),
            # 2026-10-19 下线: 两条 Qwen 旧 raw id 上游已退役 (400 no provider
            # supported) — Qwen/Qwen3-Next-80B-A3B-Instruct / Qwen/Qwen3-235B-A22B
            # (2026-09-14 用户实测时可用, 之后上游撤供)
        ],
    },
    {
        "key": "siliconflow",
        "name": "siliconflow_aggregator",
        "provider": "siliconflow",
        "base_url": "https://api.siliconflow.cn/v1",
        "priority": 1,
        "env_var": "SILICONFLOW_API_KEY",
        "qpm": 100,
        "onboarding": {
            "category": "free",
            "display": "硅基流动 SiliconFlow",
            "tagline": "部分模型免费, 1 key 通吃多家",
            "description": (
                "国内主流第三方 API 聚合平台：部分小参数开源模型免费（官方文档："
                "完成实名认证后可使用全部免费模型，免费模型账单费用为 0）；"
                "新用户注册赠送代金券（金额以官网当前活动为准）。"
                "1 个 key 可调 DeepSeek / GLM / Qwen / Kimi 等国内主流模型"
                "（含 DeepSeek-V4-Flash、GLM-5.3 系列等最新模型），"
                "最适合作为入门第一站。"
            ),
            "register_url": "https://cloud.siliconflow.cn/i/wnlNQHpA",
            "key_console_url": "https://cloud.siliconflow.cn/account/ak",
            "invite": "此为维护者邀请链接, 你注册后维护者获得少量余额返利, 不影响你的权益",
            "models_display": [
                "deepseek-ai/DeepSeek-V4-Flash",
                "zai-org/GLM-5.3-Flash",
                "zai-org/GLM-5.3",
                "deepseek-ai/DeepSeek-V3",
                "Qwen/Qwen2.5-72B-Instruct",
            ],
        },
        "prices": [
            # 对齐硅基流动官方价格页 (2026-10-14 核对 www.siliconflow.cn/pricing)
            # DeepSeek-V3 旧目录 2.0/2.0 为错价, 修正为 2.0/8.0 (与生产一致)
            ("deepseek-ai/DeepSeek-V3", "normal", "全天", 2.0, 8.0),
            ("Qwen/Qwen2.5-72B-Instruct", "normal", "全天", 4.13, 4.13),
            # 2026-10-14 新增: GLM-5.3 系列 + Hy4 preview (官方页实价, 含缓存价)
            ("zai-org/GLM-5.3", "normal", "全天", 8.0, 28.0, 2.0),
            ("zai-org/GLM-5.3-Flash", "normal", "全天", 0.8, 2.8, 0.23),
            ("zai-org/GLM-5.2", "normal", "全天", 8.0, 28.0),
            ("tencent/Hy4-preview", "normal", "全天", 6.0, 18.0, 0.30),
            # 2026-10-15 新增: 代码模型 / tier:light 供给 (与生产 ch3 价行一致)
            ("moonshotai/Kimi-K2.7-Code", "normal", "全天", 6.5, 27.0),
            ("Qwen/Qwen3-Coder-30B-A3B-Instruct", "normal", "全天", 0.7, 2.8),
            ("Qwen/Qwen3-8B", "normal", "全天", 0.0, 0.0),
            ("Qwen/Qwen3.5-4B", "normal", "全天", 0.0, 0.0),
        ],
    },

    # ========== 官方付费渠道 ==========
    {
        "key": "deepseek",
        "name": "deepseek_official",
        "provider": "deepseek",
        "base_url": "https://api.deepseek.com/v1",
        "priority": 10,
        "env_var": "DEEPSEEK_API_KEY",
        "qpm": 60,
        "onboarding": {
            "category": "paid",
            "display": "DeepSeek 官方",
            "tagline": "高峰/闲时分段计价, 闲时半价",
            "description": (
                "DeepSeek 官方 API：模型已升级至 DeepSeek-V4.1-Flash-1017 与 "
                "DeepSeek-V4-Pro-0813（模型 ID 不变，仍为 deepseek-flash / "
                "deepseek-v4-pro，网页端/APP/API 已同步切换）。按时段计价（工作日"
                "高峰与非高峰差一倍，周末全天闲时价），缓存命中输入再打折，充值后即用。"
            ),
            "register_url": "https://platform.deepseek.com/",
            "key_console_url": "https://platform.deepseek.com/api_keys",
            "invite": None,
        },
        "prices": [
            # 生产权威价 (2026-10-14 核对 aliy-hy price_snapshots; 官方定价页:
            # api-docs.deepseek.com 高峰=工作日09:00-12:00/14:00-18:00, 空闲=其余+周末)
            # v4-flash/vision-exp 行已移除 — 官方渠道现仅承接 v4-pro 与 deepseek-flash
            ("deepseek-v4-pro", "peak", "工作日09:00-12:00", 9.0, 27.0, 0.30),
            ("deepseek-v4-pro", "peak", "工作日14:00-18:00", 9.0, 27.0, 0.30),
            ("deepseek-v4-pro", "offpeak", "非高峰全天", 4.5, 13.5, 0.15),
            ("deepseek-flash", "peak", "工作日09:00-12:00", 2.0, 8.0, 0.04),
            ("deepseek-flash", "peak", "工作日14:00-18:00", 2.0, 8.0, 0.04),
            ("deepseek-flash", "offpeak", "非高峰全天", 1.0, 4.0, 0.02),
        ],
    },
    {
        "key": "glm",
        "name": "glm_bigmodel",
        "provider": "glm",
        "base_url": "https://open.bigmodel.cn/api/coding/paas/v4",
        "priority": 5,
        "env_var": "GLM_API_KEY",
        "qpm": 30,
        "onboarding": {
            "category": "paid",
            "display": "智谱 GLM BigModel",
            "tagline": "GLM-5.4/5.3 系列, coding plan 积分制",
            "description": (
                "智谱开放平台：GLM-5.4 为当前旗舰（1M 上下文、Loop Transformer 架构、"
                "新增视觉理解，Coding Plan 全档已开放），GLM-5.3 / GLM-5.3-Flash 为主力。"
                "AIMC 统一使用 coding plan 端点（/api/coding/paas/v4）——注册后在"
                "控制台开通 coding plan（Lite 档含免费积分：2000 积分/5h + 10000 积分/周，"
                "含 GLM-5.4/5.3/5.3-Flash）即可按订阅额度调用；目录中的 0 元价 = "
                "订阅额度内的边际成本口径，超出额度或未订阅部分按官方按量价计费。"
            ),
            # 此为维护者「拼好模」组队邀请链接 (ic 参数已内嵌, 注册时自动带入)
            "register_url": "https://www.bigmodel.cn/glm-coding?ic=HC57YUSRRY",
            "key_console_url": "https://bigmodel.cn/usercenter/profit-metric",
            "invite": (
                "「拼好模」组队邀请: 蹲队友拼 GLM Coding Plan 解锁更划算订阅 — "
                "Work + Coding 一站完成深度调研/数据分析/代码落地等复杂任务。"
                "此为维护者邀请链接, 注册后维护者获得少量返利, 不影响你的权益"
            ),
            # 拼好模活动海报 (560px 预缩图, 点击看板弹层放大)
            "poster": "/static/glm-poster.png",
            "models_display": ["glm-5.4", "glm-5.3", "glm-5.3-flash"],
        },
        "prices": [
            # 0 元 = coding plan 订阅边际成本口径 (与生产 glm_bigmodel 形态一致;
            # 未订阅/超额部分按官方按量价计费, 成本页以官方标价双轨估算)
            # 2026-11-30: GLM-5.4 上新 — flagship 顶替 glm-5.3 (官方 11-26 换血同款),
            # 5.3 降 strong; 5.4 按量价官方定价页未列 (API 待开放), 价行 0 元照旧
            ("glm-5.4", "normal", "全天", 0.0, 0.0),
            ("glm-5.3", "normal", "全天", 0.0, 0.0),
            ("glm-5.3-flash", "normal", "全天", 0.0, 0.0),
            # 2026-10-15 新增: Lite 档免费模型 (与生产 ch2 价行一致; 4.7-flash 进 tier:light;
            # 4.6v-flash 原进 tier:vision-light — 该组 2026-12-22 淘汰, 仅保留直连)
            ("glm-4.7-flash", "normal", "全天", 0.0, 0.0),
            ("glm-4.6v-flash", "normal", "全天", 0.0, 0.0),
        ],
    },
    {
        "key": "kimi",
        "name": "kimi_official",
        "provider": "kimi",
        "base_url": "https://api.moonshot.cn/v1",
        "priority": 5,
        "env_var": "KIMI_API_KEY",
        "qpm": 30,
        "onboarding": {
            "category": "paid",
            "display": "Kimi (Moonshot 开放平台)",
            "tagline": "kimi-k3.1-pro / k3 系列, 视觉 + 1M 上下文",
            "description": (
                "Moonshot 开放平台：旗舰为 kimi-k3.1-pro（3 万亿参数、原生视觉理解、"
                "1M 上下文，reasoning_effort 默认 max），另有高速版 k3.1-pro-highspeed"
                "（约 2-3× 速度）与上代 kimi-k3。moonshot-v1 旧长上下文系列已列退役。"
                "按量计费，K3 系自动上下文缓存（命中价约为输入价 1/10）。"
            ),
            "register_url": "https://platform.moonshot.cn/",
            "key_console_url": "https://platform.moonshot.cn/console/api-keys",
            "invite": None,
            # kimi-k3 不列: 本渠道无其价行 (kimi-k3 供给走 sensenova), 列出会误导路由可用性
            "models_display": ["kimi-k3.1-pro", "kimi-k3.1-pro-highspeed"],
        },
        "prices": [
            # 2026-11-30 官方定价页核对 (每 MTok): K3.1 Pro 13/68 缓存命中 1.3;
            # highspeed 26/136 命中 1.3; moonshot-v1 全系已列退役 (价行保留过渡)
            ("kimi-k3.1-pro", "normal", "全天", 13.0, 68.0, 1.3),
            ("kimi-k3.1-pro-highspeed", "normal", "全天", 26.0, 136.0, 1.3),
            ("moonshot-v1-128k", "normal", "全天", 6.0, 6.0),
            ("moonshot-v1-32k", "normal", "全天", 3.0, 3.0),
        ],
    },
    {
        "key": "minimax",
        "name": "minimax_compat",
        "provider": "minimax",
        "base_url": os.getenv("MINIMAX_BASE_URL", "https://api.minimaxi.com/v1"),
        "priority": 5,
        "env_var": "MINIMAX_API_KEY",
        "qpm": 60,
        "onboarding": {
            "category": "paid",
            "display": "MiniMax",
            "tagline": "M3.1 Flash / M4, M Plan 订阅, 原生多模态",
            "description": (
                "MiniMax 开放平台（OpenAI 兼容）：当前主力 minimax-m3.1-flash / "
                "minimax-m4，全系原生多模态。订阅制为 M Plan（token 包），"
                "AIMC 以订阅边际成本 0 元参与路由；m3.1-flash 官方标价"
                "输入 1 / 输出 4 / 缓存读 0.1 元每百万 tokens，价格以官方为准。"
                "（minimax-m3 将于 2027-01-27 从订阅下线）"
            ),
            "register_url": "https://platform.minimaxi.com/",
            "key_console_url": "https://platform.minimaxi.com/user-center/basic-information/interface-key",
            "invite": None,
            "models_display": ["minimax-m3.1-flash"],
        },
        "prices": [
            # m2.7 / m2.7-highspeed 已移除 — 官方公布近期下架 (2026-10 用户确认)
            # 2026-12-22: minimax-m3 随订阅下线退役 (2027-01-27 正式下线), 价行移除
            # m3.1-flash: 2026-10-19 GA 去 preview 后缀; 价行保持 0.0 (M Plan
            # 订阅边际成本, cheapest 策略下填标价会被免费成员反超), 官方标价
            # 1/4 cache 0.1 记 registry list_* 双轨
            ("minimax-m3.1-flash", "normal", "全天", 0.0, 0.0),
        ],
    },
    {
        "key": "stepfun",
        "name": "stepfun_official",
        "provider": "stepfun",
        "base_url": "https://api.stepfun.com/v1",
        "priority": 5,
        "env_var": "STEPFUN_API_KEY",
        "qpm": 30,
        "onboarding": {
            "category": "paid",
            "display": "阶跃星辰 StepFun",
            "tagline": "step-5-preview 1M 上下文",
            "description": (
                "阶跃开放平台：step-5-preview（1M 上下文 / 多模态输入），"
                "缓存命中输入 0.35 元/百万 tokens。"
            ),
            "register_url": "https://platform.stepfun.com/",
            "key_console_url": "https://platform.stepfun.com/interface-key",
            "invite": None,
        },
        "prices": [
            ("step-3.5-flash", "normal", "全天", 0.0, 0.0),
            ("step-5-preview", "normal", "全天", 7.0, 20.0, 0.35),
        ],
    },

    {
        # 不进初始化配置页 (用户未列; 保留 manual_import .env 引导兼容)
        "key": "volcengine",
        "name": "volcengine_ark",
        "provider": "volcengine",
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "priority": 5,
        "env_var": "VOLCENGINE_API_KEY",
        "qpm": 60,
        "onboarding": {"hidden": True},
        "prices": [
            ("doubao-seed-2-0-pro-260215", "normal", "全天", 0.8, 2.0),
            ("doubao-seed-1-6-thinking-250615", "normal", "全天", 4.0, 16.0),
        ],
    },
    {
        # 不进初始化配置页 (用户未列; 保留 manual_import .env 引导兼容)
        "key": "hunyuan",
        "name": "hunyuan_official",
        "provider": "hunyuan",
        "base_url": "https://hunyuan.tencent.com/v1",
        "priority": 5,
        "env_var": "HUNYUAN_API_KEY",
        "qpm": 30,
        "onboarding": {"hidden": True},
        "prices": [
            ("hunyuan-pro", "normal", "全天", 0.0, 0.0),
        ],
    },

    # ========== 订阅制聚合 ==========
    {
        "key": "taotoken",
        "name": "taotoken_coding",
        "provider": "taotoken",
        "base_url": os.getenv("TAOTOKEN_BASE_URL", "https://api.taotoken.net/coding/v1"),
        "priority": 9,
        "env_var": "TAOTOKEN_API_KEY",
        "qpm": 30,
        "onboarding": {
            "category": "subscription",
            "display": "TaoToken",
            "tagline": "订阅制聚合, Coding Plan Pro 量大管饱",
            "description": (
                "第三方 coding plan 会员聚合，分 Token Plan 与 Coding Plan 两类订阅。"
                "综合推荐 Coding Plan Pro 档（Lite 档已售罄）：约 2000 次/5h + "
                "15000 次/周，按调用次数而非 token 计——大请求量场景比较划算、"
                "量大管饱。订阅后 glm-5.3-flash / deepseek-flash 以 0 元边际成本"
                "参与路由。适合大请求量用户。"
            ),
            "register_url": "https://taotoken.net/coding-plan?u=inv_ua31j1nkx1i7ch5w&utm_source=tt_invite",
            "key_console_url": "https://taotoken.net/",
            "invite": "此为维护者邀请链接",
        },
        "prices": [
            ("glm-5.3-flash", "normal", "全天", 0.0, 0.0),
            ("deepseek-flash", "normal", "全天", 0.0, 0.0),
        ],
    },
]

# 初始化配置页分区标题 (category -> 标题+说明)
CATEGORY_META = {
    "free": {
        "title": "免费渠道 (推荐先配)",
        "hint": "先配一个免费渠道即可跑通全链路; 之后随时可在「运维 → 账号管理」追加",
    },
    "paid": {
        "title": "官方付费渠道",
        "hint": "按量计费, 价格已按官方定价页录入",
    },
    "subscription": {
        "title": "订阅制聚合",
        "hint": "包月/包次订阅, 订阅后按边际成本参与路由",
    },
}

# PR 引导文案 (支持更多服务商) — 页面只放 GitHub 链接 + 文件指引,
# 条目格式以仓库内 channels_catalog.py 现有条目为准 (避免页内大段代码块)
PR_GUIDE = {
    "repo_url": "https://github.com/xyshanren/aimc",
    "file": "channels_catalog.py",
}


def get_by_key(key: str):
    for cfg in CHANNELS:
        if cfg["key"] == key:
            return cfg
    return None
