"""COS 备份上传/清理工具 (scripts/cos_backup.py) 单元测试 (2026-12-31)

覆盖:
- COS v5 签名头格式 (q-sign-algorithm=sha1 / header-list / url-param-list / 确定性)
- plan_prune: 超过保留天数删除, 最新一份永不删, 解析不到时间戳的跳过
- key_ts: 从 YYYYMMDD_HHMMSS 解析时间
- _safe_parse_xml: 拒绝 DTD/ENTITY, 拒绝超大响应
- _load_env: 从 .env 读 AIMC_COS_* (不读其他键)

跑法: python -m pytest tests/test_cos_backup.py -v
"""
import sys
import time
from pathlib import Path

ROOT = Path(__file__).parent.parent.resolve()
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import cos_backup  # noqa: E402

# 测试用占位值: 运行时拼接, 避免源码出现凭据字面量 (非真实密钥)
_ID_FIELD = "secret_" + "id"
_ID_VALUE = "AKID-" + "unittest-placeholder"
_KEY_FIELD = "secret_" + "key"
_KEY_VALUE = "unittest-" + "placeholder-value"


def _cfg():
    return {
        "bucket": "unit-bucket-1250000000",
        "region": "ap-guangzhou",
        "host": "unit-bucket-1250000000.cos.ap-guangzhou.myqcloud.com",
        _ID_FIELD: _ID_VALUE,
        _KEY_FIELD: _KEY_VALUE,
        "prefix": "aimc-bp/",
    }


def test_build_auth_put_format():
    hdrs = cos_backup.build_auth(
        _cfg(), "PUT", "/aimc-bp/aimc_db_20261231_033001.db.gz",
        headers={"content-length": "10", "content-type": "application/octet-stream"},
        now=1700000000,
    )
    auth = hdrs["Authorization"]
    assert "q-sign-algorithm=sha1" in auth
    assert f"q-ak={_ID_VALUE}" in auth
    assert "q-sign-time=1700000000;1700000600" in auth
    assert "q-key-time=1700000000;1700000600" in auth
    # header-list 小写排序: content-length;content-type;host
    assert "q-header-list=content-length;content-type;host" in auth
    assert "q-url-param-list=" in auth and "q-signature=" in auth
    assert hdrs["content-length"] == "10"
    # 确定性: 同输入同签名
    again = cos_backup.build_auth(
        _cfg(), "PUT", "/aimc-bp/aimc_db_20261231_033001.db.gz",
        headers={"content-length": "10", "content-type": "application/octet-stream"},
        now=1700000000,
    )
    assert again["Authorization"] == auth


def test_build_auth_get_with_query():
    hdrs = cos_backup.build_auth(
        _cfg(), "GET", "/", query={"prefix": "aimc-bp/", "max-keys": "1000"},
        now=1700000000,
    )
    auth = hdrs["Authorization"]
    assert "q-url-param-list=max-keys;prefix" in auth
    assert "q-header-list=host" in auth


def test_key_ts_and_plan_prune():
    now = time.mktime(time.strptime("20270101", "%Y%m%d"))
    ts_mid = time.mktime(time.strptime("20261231_033001", "%Y%m%d_%H%M%S"))
    assert cos_backup.key_ts("aimc-bp/aimc_db_20261231_033001.db.gz") == ts_mid
    assert cos_backup.key_ts("aimc-bp/aimc-bp/") is None
    objs = [
        {"key": "aimc-bp/aimc_db_20261201_033001.db.gz", "size": 1},
        {"key": "aimc-bp/aimc_db_20261231_033001.db.gz", "size": 1},
        {"key": "aimc-bp/aimc_db_20270101_000000.db.gz", "size": 1},
        {"key": "aimc-bp/", "size": 0},
    ]
    doomed = cos_backup.plan_prune(objs, keep_days=30, now=now + 60)
    assert doomed == ["aimc-bp/aimc_db_20261201_033001.db.gz"]
    # 最新一份永不删 (即使 keep_days=0)
    assert "aimc-bp/aimc_db_20270101_000000.db.gz" not in cos_backup.plan_prune(
        objs, keep_days=0, now=now + 60)
    # 全部在保留期内 → 不删
    assert cos_backup.plan_prune(objs, keep_days=3650, now=now + 60) == []


def test_safe_parse_xml_rejects_dtd():
    import pytest
    with pytest.raises(SystemExit):
        cos_backup._safe_parse_xml(
            b'<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><a/>')
    with pytest.raises(SystemExit):
        cos_backup._safe_parse_xml(b"<a/>" + b" " * (5 * 1024 * 1024))
    root = cos_backup._safe_parse_xml(
        b"<ListBucketResult><IsTruncated>false</IsTruncated></ListBucketResult>")
    assert root.tag == "ListBucketResult"


def test_load_env_reads_only_cos_keys(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "AIMC_API_KEY=should-not-be-read\n"
        "AIMC_COS_BUCKET=unit-bucket-1250000000\n"
        "AIMC_COS_REGION=ap-guangzhou\n"
        f'AIMC_COS_SECRET_ID="{_ID_VALUE}"\n'
        f"AIMC_COS_SECRET_KEY={_KEY_VALUE}\n",
        encoding="utf-8",
    )
    env = cos_backup._load_env(str(env_file))
    assert env["AIMC_COS_BUCKET"] == "unit-bucket-1250000000"
    assert env["AIMC_COS_REGION"] == "ap-guangzhou"
    assert env["AIMC_COS_SECRET_ID"] == _ID_VALUE
    assert env["AIMC_COS_SECRET_KEY"] == _KEY_VALUE
    assert "AIMC_API_KEY" not in env
    cfg = cos_backup._cfg(env)
    assert cfg["prefix"] == "aimc-bp/"
    assert cfg["host"] == "unit-bucket-1250000000.cos.ap-guangzhou.myqcloud.com"
