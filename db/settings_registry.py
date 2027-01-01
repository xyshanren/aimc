"""运行时配置键注册表 (settings_runtime) — C4 (2027-01-01)

配置两层平面 + 代码默认:
  L1  settings_runtime (DB 表 settings_runtime, dashboard/API/脚本可改, 无需重启)
  L2  Settings (.env 文件 / 环境变量, 启动时 pydantic-settings 加载)
  L3  代码默认值 (config.py 字段默认 / 模块常量)

生效优先级 (高 → 低):
  settings_runtime[key]  >  环境变量 (AIMC_* / OPENAI_* / AIMC_MASTER_KEY)
  >  .env 文件  >  代码默认值

- Settings 内部由 pydantic-settings 决定: 环境变量 > .env > 默认值 (见 config.py)。
- 只有本表登记的键才会被 settings_runtime 覆盖 (各消费方读 runtime 优先, 缺失回落 Settings)。
- 只写不读的内部状态键 (统计/标记) 也登记, 让运维总览能识别 DB 里的"未知键"漂移。

新增 runtime 键: 1) 本表加一条  2) 消费方用 runtime 优先读 (alerter.get_runtime_override 等)
  3) 若允许 dashboard 改 → writable=True (自动进入 ALLOWED_RUNTIME_KEYS)  4) 测试。

完整优先级说明与定时周期来源表: docs/dev/config-precedence.md
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RuntimeKey:
    key: str          # settings_runtime.key
    label: str        # 中文说明
    default: str      # 回落来源/默认值说明
    consumer: str     # 读取方
    writable: bool = False   # 允许 PUT /api/settings/runtime 写 (dashboard 可改)


RUNTIME_KEYS: dict[str, RuntimeKey] = {
    r.key: r for r in (
        RuntimeKey(
            "alert_channel", "告警通道 (log / bark / feishu / serverchan)",
            "AIMC_ALERT_CHANNEL, 默认 log", "intelligence/alerter.py", True,
        ),
        RuntimeKey(
            "bark_key", "Bark device key",
            "AIMC_BARK_KEY, 默认空", "intelligence/alerter.py", True,
        ),
        RuntimeKey(
            "bark_server", "Bark 服务地址",
            "AIMC_BARK_SERVER, 默认 https://api.day.app", "intelligence/alerter.py", True,
        ),
        RuntimeKey(
            "serverchan_key", "Server 酱 SendKey",
            "AIMC_SERVERCHAN_KEY, 默认空", "intelligence/alerter.py", True,
        ),
        RuntimeKey(
            "feishu_webhook_url", "飞书机器人 webhook",
            "AIMC_FEISHU_WEBHOOK_URL, 默认空", "intelligence/alerter.py", True,
        ),
        RuntimeKey(
            "price_alert_threshold", "价格波动告警阈值 (%)",
            "AIMC_PRICE_ALERT_THRESHOLD_PCT, 默认 30.0", "intelligence/price_alert.py", True,
        ),
        RuntimeKey(
            "router_score_weights", "路由 score 5 维权重 (JSON)",
            "gateway/router.py __init__ 默认权重", "gateway/router.py", True,
        ),
        RuntimeKey(
            "embeddings_usage_caps", "embeddings/rerank 用量上限 (JSON)",
            "空 dict (不限额)", "gateway/embeddings.py", False,
        ),
        RuntimeKey(
            "intel_prescreen", "情报预筛开关/阈值 (JSON)",
            "默认关 {enabled: false}", "intelligence/prescreen.py", False,
        ),
        RuntimeKey(
            "intel_prescreen_stats", "情报预筛运行统计 (只写)",
            "(运行统计, 非配置)", "intelligence/prescreen.py", False,
        ),
        RuntimeKey(
            "onboarding_done", "初始化引导完成标记",
            "未完成", "dashboard/onboarding.py", False,
        ),
        RuntimeKey(
            "no_active_alert_counts", "no_active 告警抑制计数 (只写)",
            "(运行计数, 非配置)", "intelligence/v44_alerts.py", False,
        ),
    )
}

WRITABLE_RUNTIME_KEYS: frozenset = frozenset(
    k for k, v in RUNTIME_KEYS.items() if v.writable
)


def is_known_key(key: str) -> bool:
    return key in RUNTIME_KEYS


def unknown_keys(keys) -> list:
    """DB 里存在但注册表未登记的键 (配置漂移)"""
    return sorted(k for k in keys if k not in RUNTIME_KEYS)


def precedence() -> str:
    """生效优先级一句话 (文档/API 自检用)"""
    return "settings_runtime[DB] > 环境变量 > .env > 代码默认值"
