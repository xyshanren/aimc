"""退役 tier:code 迁移脚本测试 (2026-12-09)

覆盖 db/migrations/2026_12_09_v6x_retire_tier_code.py:
1. dry-run 不改库
2. apply: 现役成员软删 (已软删的历史行不动) + 未闭环的"移出 tier:code"建议闭环
   + 组定义删除; 价行/其他组的建议不受影响
3. 幂等: 重跑零变更
4. 前置检查: 有组的 fallback_group 指向 tier:code → 阻断

临时 sqlite 文件, 表结构照搬生产 DDL (只列本脚本读写的列)。
跑法: python -m pytest tests/test_v6x_retire_tier_code.py -q
"""

import importlib.util
import os
import sqlite3
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent
_SCRIPT = PROJECT_ROOT / "db" / "migrations" / "2026_12_09_v6x_retire_tier_code.py"

_DDL = """
CREATE TABLE model_groups (
    id INTEGER NOT NULL PRIMARY KEY, group_id TEXT NOT NULL, display_name TEXT,
    tier TEXT, capabilities TEXT, min_context INTEGER, require_vision INTEGER,
    strategy TEXT, fallback_group TEXT, enabled INTEGER, sort_order INTEGER,
    created_at DATETIME, updated_at DATETIME, UNIQUE (group_id));
CREATE TABLE model_group_members (
    id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, group_id TEXT NOT NULL,
    model_id TEXT NOT NULL, priority INTEGER, weight FLOAT, max_cost_ratio FLOAT,
    added_by TEXT, created_at DATETIME, is_active INTEGER NOT NULL DEFAULT 1,
    removed_at DATETIME, removed_reason TEXT, removed_by TEXT);
CREATE UNIQUE INDEX uq_mgm_group_model_active
    ON model_group_members (group_id, model_id) WHERE is_active = 1;
CREATE TABLE model_change_suggestions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, model_id TEXT NOT NULL,
    change_type TEXT NOT NULL, suggested_value TEXT, current_value TEXT,
    reason TEXT, confidence REAL, based_on TEXT, status TEXT DEFAULT 'pending',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP, reviewed_at DATETIME,
    reviewed_by TEXT, applied_at DATETIME);
CREATE TABLE price_snapshots (
    id INTEGER NOT NULL PRIMARY KEY, channel_id INTEGER NOT NULL, model TEXT NOT NULL);
"""

_TMP_DIR = tempfile.mkdtemp(prefix="aimc_retire_code_")


def _load():
    spec = importlib.util.spec_from_file_location("retire_tier_code", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _dicts(cur) -> list[dict]:
    """游标 → dict 列表 (SQL 一律写在调用处的字面量里)"""
    return [dict(r) for r in cur.fetchall()]


def _db(name: str) -> sqlite3.Connection:
    path = os.path.join(_TMP_DIR, name + ".db")
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(_DDL)
    conn.executemany(
        "INSERT INTO model_groups (id, group_id, display_name, capabilities, "
        "fallback_group, enabled, sort_order) VALUES (?, ?, ?, ?, ?, ?, ?)",
        [(1, "tier:strong", "主力通用组", None, "tier:balanced", 1, 20),
         (6, "tier:code", "代码专用组", '["code_specialized"]', "tier:balanced", 1, 50)])
    conn.executemany(
        "INSERT INTO model_group_members (id, group_id, model_id, priority, added_by, "
        "is_active, removed_reason) VALUES (?, ?, ?, ?, ?, ?, ?)",
        [(179, "tier:code", "deepseek-v4-flash", 110, "manual", 0, "deprecated"),
         (195, "tier:code", "kimi-k2.7-code", 100, "manual-20261015", 1, None),
         (196, "tier:code", "qwen3-coder-30b-a3b-instruct", 105, "manual-20261015", 1, None),
         (200, "tier:strong", "glm-5.2", 108, "manual", 1, None)])
    # 生产实录: P3 回流行 suggested_value 留空, 组名在 based_on/current_value
    conn.executemany(
        "INSERT INTO model_change_suggestions (id, model_id, change_type, suggested_value, "
        "current_value, based_on, status, reviewed_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [(32, "kimi-k2.7-code", "remove_from_group", "", "tier:code",
          '{"source": "usage_feedback", "group_id": "tier:code"}', "pending", None),
         (33, "qwen3-coder-30b-a3b-instruct", "remove_from_group", "tier:code", None,
          None, "approved", "dashboard_user"),
         # 不该被动: 目标是别的组 / 已闭环的行
         (40, "glm-5.2", "remove_from_group", "tier:strong", "tier:strong", None,
          "pending", None),
         (41, "deepseek-v4-flash", "remove_from_group", "tier:code", "tier:code", None,
          "rejected", "dashboard_user")])
    conn.execute("INSERT INTO price_snapshots VALUES (212, 3, 'kimi-k2.7-code')")
    conn.commit()
    return conn


def _members(conn) -> dict[int, dict]:
    rows = _dicts(conn.execute(
        "SELECT id, model_id, is_active, priority, removed_reason, removed_by "
        "FROM model_group_members ORDER BY id"))
    return {r["id"]: r for r in rows}


def _suggestions(conn) -> dict[int, dict]:
    rows = _dicts(conn.execute(
        "SELECT id, status, reviewed_by, applied_at FROM model_change_suggestions"))
    return {r["id"]: r for r in rows}


def test_dry_run_changes_nothing():
    mod = _load()
    conn = _db("dry")
    stats = mod.run(conn, apply=False)
    conn.commit()
    assert stats["member_ids"] == [195, 196] and stats["suggestion_ids"] == [32, 33]
    assert stats["group_deleted"] is False
    assert len(_dicts(conn.execute(
        "SELECT id FROM model_groups WHERE group_id = 'tier:code'"))) == 1
    assert len(_dicts(conn.execute(
        "SELECT id FROM model_group_members WHERE is_active = 1"))) == 3
    assert _suggestions(conn)[32]["status"] == "pending"
    conn.close()


def test_apply_retires_group_and_is_idempotent():
    mod = _load()
    conn = _db("apply")
    assert mod.precheck(conn) == []

    stats = mod.run(conn, apply=True)
    conn.commit()

    assert stats["group_deleted"] is True
    assert _dicts(conn.execute(
        "SELECT id FROM model_groups WHERE group_id = 'tier:code'")) == []
    assert _dicts(conn.execute("SELECT group_id FROM model_groups")) == [{"group_id": "tier:strong"}]

    members = _members(conn)
    # 现役的两个 → 软删, 优先级留档 (可回滚)
    assert members[195]["is_active"] == 0 and members[196]["is_active"] == 0
    assert members[195]["removed_reason"] == "group_retired"
    assert members[195]["priority"] == 100 and members[196]["priority"] == 105
    # 历史软删行与其他组成员不动
    assert members[179]["removed_reason"] == "deprecated"
    assert members[200]["is_active"] == 1

    sugg = _suggestions(conn)
    assert sugg[32]["status"] == "applied" and sugg[32]["reviewed_by"] == "tier:code-retired"
    assert sugg[33]["status"] == "applied" and sugg[33]["reviewed_by"] == "dashboard_user"
    assert sugg[32]["applied_at"] and sugg[33]["applied_at"]
    assert sugg[40]["status"] == "pending", "目标是别的组的建议不应被动"
    assert sugg[41]["status"] == "rejected", "已闭环的行不应被改写"

    # 价行不动 (代码模型仍可按精确模型名直连)
    assert _dicts(conn.execute("SELECT model FROM price_snapshots")) == [
        {"model": "kimi-k2.7-code"}]

    # 幂等: 重跑零变更
    again = mod.run(conn, apply=True)
    conn.commit()
    assert again == {"member_ids": [], "suggestion_ids": [], "group_deleted": False}
    assert len(_dicts(conn.execute(
        "SELECT id FROM model_group_members WHERE is_active = 0"))) == 3

    conn.close()


def test_precheck_blocks_when_fallback_points_to_code_group():
    mod = _load()
    conn = _db("precheck")
    conn.execute(
        "UPDATE model_groups SET fallback_group = 'tier:code' WHERE group_id = 'tier:strong'")
    conn.commit()
    blockers = mod.precheck(conn)
    assert len(blockers) == 1 and "tier:strong" in blockers[0]
    conn.close()
