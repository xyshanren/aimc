"""退役 tier:code (代码专用组) — 存量库收敛 (2026-12-09, 用户拍板)

背景:
  tier:code 生产全历史仅 69 次调用, 且止于 2026-09-12 (近 3 个月零调用);
  两个现役成员 kimi-k2.7-code / qwen3-coder-30b-a3b-instruct 历史调用为 0。
  代码侧已去引用 (db/seed_default.DEFAULT_GROUPS / channels_catalog /
  gateway/group_rules.GROUP_TIER_POLICY / suggest_changes 保护集) — 新库不再
  建该组; 种子是 ensure 语义 (只补缺失不删行), 存量库需本脚本收敛。

步骤 (全部幂等, 重跑零变更):
1. model_group_members: tier:code 现役成员软删
   (is_active=0, removed_reason='group_retired') — 保留审计, 优先级原值留档
2. model_change_suggestions: 针对 tier:code 的未闭环 remove_from_group 建议
   (pending/approved) → applied。组已不存在, "移出"事实上已达成; 留着会成为
   看板里一条永远应用不了的待审项 (应用器对不存在的组返回 SKIP)
3. model_groups: 删除 tier:code 行

不动: model_registry 行 / 价行 (两个代码模型仍可按精确模型名直连) /
usage_logs 历史计量 / 此前已软删的成员行 / registry 的 code_specialized 标签
(描述性, 无组再要求该能力)。

前置检查 (命中即中止, 需人工先处理):
- 其他组的 fallback_group 指向 tier:code (回退链会落到不存在的组)
- api_keys.allowed_groups 含 tier:code 不阻断 (该 key 仍可用其他组), 执行后
  model="tier:code" 的请求会按"组不存在"被拒

用法:
    python db/migrations/2026_12_09_v6x_retire_tier_code.py            # dry-run
    python db/migrations/2026_12_09_v6x_retire_tier_code.py --apply    # 实际执行
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).parent.parent.parent
sys.path.insert(0, str(ROOT))

CODE_GROUP_ID = "tier:code"
REMOVED_REASON = "group_retired"
REMOVED_BY = "2026_12_09_v6x_retire_tier_code.py"
# 未审 (pending) 的建议被本脚本闭环时记的审批人; 已批准的保留原 reviewed_by
REVIEWED_BY = "tier:code-retired"


def get_db_path() -> str:
    import config
    db_path = config.settings.db_path
    if db_path == ":memory:":
        return "/tmp/test_aimc.db"
    return db_path


def _now() -> str:
    # 库内时间统一本地时间 (V6.4.1: 禁 utcnow / func.now)
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")


def _target_group(row) -> str | None:
    """remove_from_group 建议的目标组
    (与 scripts/apply_suggestions._remove_target_group 同序:
     suggested_value → based_on.group_id → current_value)"""
    if row["suggested_value"]:
        return row["suggested_value"]
    if row["based_on"]:
        try:
            gid = json.loads(row["based_on"]).get("group_id")
        except (TypeError, ValueError, AttributeError):
            gid = None
        if gid:
            return gid
    return row["current_value"] or None


def precheck(conn: sqlite3.Connection) -> list[str]:
    """返回阻断项 (非空则不得执行)"""
    blockers: list[str] = []
    refs = conn.execute(
        "SELECT group_id FROM model_groups WHERE fallback_group = ?",
        (CODE_GROUP_ID,),
    ).fetchall()
    if refs:
        blockers.append("以下组的 fallback_group 指向 " + CODE_GROUP_ID + ": "
                        + ", ".join(r["group_id"] for r in refs)
                        + " — 先改它们的回退目标")
    return blockers


def run(conn: sqlite3.Connection, apply: bool) -> dict:
    """执行三步收敛, 返回统计 {member_ids, suggestion_ids, group_deleted}"""
    conn.row_factory = sqlite3.Row
    now = _now()
    stats = {"member_ids": [], "suggestion_ids": [], "group_deleted": False}

    # ============ 1. 现役成员软删 ============
    print("\n=== 1. model_group_members 现役成员软删 ===")
    members = conn.execute(
        "SELECT id, model_id, priority, added_by FROM model_group_members "
        "WHERE group_id = ? AND is_active = 1 ORDER BY priority",
        (CODE_GROUP_ID,),
    ).fetchall()
    if not members:
        print("  [OK] 无现役成员")
    for m in members:
        print("  [TO-SOFT-DELETE] id=", m["id"], "model=", m["model_id"],
              "priority=", m["priority"], "added_by=", m["added_by"])
        stats["member_ids"].append(m["id"])
        if apply:
            conn.execute(
                "UPDATE model_group_members SET is_active = 0, removed_at = ?, "
                "removed_reason = ?, removed_by = ? WHERE id = ?",
                (now, REMOVED_REASON, REMOVED_BY, m["id"]),
            )

    # ============ 2. 未闭环的 remove_from_group 建议 ============
    print("\n=== 2. model_change_suggestions (移出 " + CODE_GROUP_ID + ") ===")
    rows = conn.execute(
        "SELECT id, model_id, status, suggested_value, current_value, based_on, reviewed_by "
        "FROM model_change_suggestions "
        "WHERE change_type = 'remove_from_group' AND status IN ('pending', 'approved')",
    ).fetchall()
    n_hit = 0
    for r in rows:
        if _target_group(r) != CODE_GROUP_ID:
            continue
        n_hit += 1
        print("  [TO-CLOSE] id=", r["id"], "model=", r["model_id"],
              "status=", r["status"], "→ applied")
        stats["suggestion_ids"].append(r["id"])
        if apply:
            if r["status"] == "pending":
                conn.execute(
                    "UPDATE model_change_suggestions SET status = 'applied', "
                    "applied_at = ?, reviewed_at = ?, reviewed_by = ? WHERE id = ?",
                    (now, now, REVIEWED_BY, r["id"]),
                )
            else:
                conn.execute(
                    "UPDATE model_change_suggestions SET status = 'applied', "
                    "applied_at = ? WHERE id = ?",
                    (now, r["id"]),
                )
    if not n_hit:
        print("  [OK] 无未闭环建议")

    # ============ 3. 删除组定义 ============
    print("\n=== 3. model_groups 删除组定义 ===")
    grp = conn.execute(
        "SELECT * FROM model_groups WHERE group_id = ?", (CODE_GROUP_ID,)
    ).fetchone()
    if grp is None:
        print("  [OK] 组不存在 (已退役)")
    else:
        print("  [TO-DELETE] 定义 (回滚用):")
        for key in grp.keys():
            print("      ", key, "=", grp[key])
        if apply:
            n_active = conn.execute(
                "SELECT COUNT(*) FROM model_group_members "
                "WHERE group_id = ? AND is_active = 1",
                (CODE_GROUP_ID,),
            ).fetchone()[0]
            if n_active:
                print("  [FAIL] 仍有", n_active, "个现役成员 (步骤 1 之后有新写入), 中止")
                conn.rollback()
                raise SystemExit(2)
            conn.execute(
                "DELETE FROM model_groups WHERE group_id = ?", (CODE_GROUP_ID,)
            )
            stats["group_deleted"] = True

    return stats


def _print_rollback(stats: dict) -> None:
    """被删/被改行的回滚 SQL (成员行与组定义只软删/打印, 可原样恢复)"""
    if not stats["member_ids"] and not stats["group_deleted"]:
        return
    print("\n=== 回滚 SQL (如需恢复 tier:code) ===")
    if stats["member_ids"]:
        print("UPDATE model_group_members SET is_active = 1, removed_at = NULL, "
              "removed_reason = NULL, removed_by = NULL WHERE id IN ("
              + ", ".join(str(i) for i in stats["member_ids"]) + ");")
    if stats["suggestion_ids"]:
        print("-- 建议状态按需改回 ('pending' 或 'approved'), applied_at 置空:")
        print("UPDATE model_change_suggestions SET status = 'pending', applied_at = NULL "
              "WHERE id IN (" + ", ".join(str(i) for i in stats["suggestion_ids"]) + ");")
    if stats["group_deleted"]:
        print("INSERT INTO model_groups (group_id, display_name, tier, capabilities, min_context, "
              "require_vision, strategy, fallback_group, enabled, sort_order) "
              "VALUES ('tier:code', '代码专用组', NULL, '[\"code_specialized\"]', 0, 0, "
              "'cheapest', 'tier:balanced', 1, 50);")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    db_path = get_db_path()
    print("db path:", db_path)
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row

    blockers = precheck(conn)
    if blockers:
        print("\n[FAIL] 前置检查未通过, 未做任何修改:")
        for b in blockers:
            print("  -", b)
        conn.close()
        raise SystemExit(2)

    stats = run(conn, args.apply)
    if args.apply:
        conn.commit()
        _print_rollback(stats)
    conn.close()
    print("\n完成 (dry-run, 未修改)" if not args.apply else "\n完成 (已执行)")


if __name__ == "__main__":
    main()
