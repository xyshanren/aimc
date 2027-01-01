"""C4 (2027-01-01): 运行时配置键注册表 (db/settings_registry.py) 与配置优先级文档

覆盖:
- RUNTIME_KEYS 登记完整性 (label / default / consumer 非空)
- dashboard PUT 白名单 ALLOWED_RUNTIME_KEYS == WRITABLE_RUNTIME_KEYS (单一事实源)
- unknown_keys 漂移检测
- precedence 字符串
- ops._config_summary: 覆盖键列表 + unknown_keys + 不回显值 (只回显 value_len)
- docs/dev/config-precedence.md 存在且含优先级 / 调度周期两节

跑法: python -m pytest tests/test_settings_registry.py -v
"""
import sys
import types
from pathlib import Path

ROOT = Path(__file__).parent.parent.resolve()
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _install_mock_env():
    class _MockSettings:
        openai_api_key = "sk-test"
        openai_base_url = "https://mock.local/v1"
        parse_model = "gpt-4o-mini"
        parse_confidence_threshold = 0.6
        crawl_enabled = True
        aimc_master_key = "test-key"
        route_refresh_interval = 600
        db_url = "sqlite+aiosqlite:///:memory:"
        db_path = "./data/aimc.db"
        port = 8080

    sys.modules.setdefault("config", types.ModuleType("config"))
    sys.modules["config"].settings = _MockSettings()


_install_mock_env()


def test_registry_entries_complete():
    from db.settings_registry import RUNTIME_KEYS
    expected = {
        "alert_channel", "bark_key", "bark_server", "serverchan_key",
        "feishu_webhook_url", "price_alert_threshold", "router_score_weights",
        "embeddings_usage_caps", "intel_prescreen", "intel_prescreen_stats",
        "onboarding_done", "no_active_alert_counts",
    }
    assert set(RUNTIME_KEYS) == expected
    for key, meta in RUNTIME_KEYS.items():
        assert meta.key == key
        assert meta.label and meta.default and meta.consumer, key


def test_allowed_runtime_keys_single_source():
    from db.settings_registry import WRITABLE_RUNTIME_KEYS
    from dashboard.api.common import ALLOWED_RUNTIME_KEYS
    assert set(ALLOWED_RUNTIME_KEYS) == set(WRITABLE_RUNTIME_KEYS)
    assert ALLOWED_RUNTIME_KEYS == {
        "alert_channel", "bark_key", "bark_server", "serverchan_key",
        "feishu_webhook_url", "price_alert_threshold", "router_score_weights",
    }


def test_unknown_keys_and_precedence():
    from db.settings_registry import unknown_keys, precedence
    assert unknown_keys(["alert_channel", "intel_prescreen", "legacy_foo", "aaa"]) == [
        "aaa", "legacy_foo",
    ]
    assert "settings_runtime" in precedence() and ".env" in precedence()


def test_ops_config_summary(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.pool import StaticPool

    from db.models import Base, SettingsRuntime
    import dashboard.ops as ops

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(SettingsRuntime.__table__.insert(), [
            {"key": "alert_channel", "value": "feishu"},
            {"key": "router_score_weights", "value": '{"W_PRICE":0.4}'},
            {"key": "mystery_key", "value": "secret-value-xyz"},
        ])
    monkeypatch.setattr(ops, "sync_engine", engine)

    cfg = ops._config_summary()
    assert "settings_runtime" in cfg["precedence"]
    assert cfg["runtime_keys"] == 3
    assert cfg["unknown_keys"] == ["mystery_key"]
    by_key = {o["key"]: o for o in cfg["overrides"]}
    assert by_key["alert_channel"]["known"] is True
    assert by_key["alert_channel"]["writable"] is True
    assert by_key["router_score_weights"]["writable"] is True
    assert by_key["mystery_key"]["known"] is False
    assert by_key["mystery_key"]["writable"] is False
    # 不回显值 (可能是密钥/URL), 只给长度
    assert "value" not in by_key["mystery_key"]
    assert by_key["mystery_key"]["value_len"] == len("secret-value-xyz")
    assert all("secret-value-xyz" not in str(o) for o in cfg["overrides"])


def test_config_precedence_doc_exists():
    doc = ROOT / "docs" / "dev" / "config-precedence.md"
    text = doc.read_text(encoding="utf-8")
    assert "settings_runtime" in text and "环境变量" in text and ".env" in text
    assert "调度周期来源" in text and "job_registry.py" in text
    for key in ("alert_channel", "price_alert_threshold", "router_score_weights",
                "intel_prescreen", "embeddings_usage_caps"):
        assert key in text, key
