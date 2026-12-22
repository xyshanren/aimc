"""退役 minimax-m3 + 淘汰 tier:vision-light + tier:balanced 补位 Qwen3.8-27B (2026-12-22, 用户拍板)

背景:
- MiniMax 官方公告: 2026-12-28 起 M3 停止向新用户开放, 2027-01-27 自订阅正式下线
  → AIMC 提前切换 (现有订阅可调用至 1/27, 留观察窗口)。
- 现代旗舰模型普遍多模态 (tier:flagship/tier:strong 成员均已支持视觉),
  tier:vision-light 已无存在必要 → 淘汰; tier:vision 进入预退役阶段
  (fallback_group=NULL: 成员全灭/纯文本请求返回 503, 不静默降级文本组)。
- tier:balanced 在 minimax-m3 退役后只剩 sensenova-6.8-flash-lite (免费池长期 429),
  需要补位: 实测 ModelScope 上游 Qwen/Qwen3.8-27B 可调用 (200 + JSON 合规,
  原生 262K ctx) → 新增规范模型 qwen3.8-27b (T2/text) + modelscope 0 元供给。
  注: /v1/models 列表里的 Qwen3.5 系 / Kimi-K3.1-Pro / MiniMax-M3 推理均 400
  "no provider supported", 上游列表不作接入依据。

步骤 (全部幂等, 重跑零变更):
1. model_groups: tier:vision.fallback_group → NULL (预退役); 删除 tier:vision-light 组
2. model_group_members:
   - tier:vision-light 现役成员全部软删 (removed_reason='group_retired')
   - tier:balanced/minimax-m3 软删 (removed_reason='model_retired')
   - tier:balanced 新增 qwen3.8-27b (priority=110, 接替 m3 位次)
3. model_registry: minimax-m3 → status='deprecated'; INSERT qwen3.8-27b (T2/text/active)
4. price_snapshots: 删除 minimax_compat/minimax-m3 行; modelscope_inference 新增
   qwen3.8-27b 规范行 (raw=Qwen/Qwen3.8-27B) + raw 直连行 (0/0)
5. api_keys.allowed_groups: 清理 tier:vision-light 引用 (不清理不阻断其他组)
6. model_change_suggestions: 针对 tier:vision-light 的未闭环 remove_from_group 建议闭环

前置检查 (命中即中止):
- 除 tier:vision 外还有组的 fallback_group 指向 tier:vision-light
- modelscope_inference 渠道不存在

不动: usage_logs 历史计量 / model_registry minimax-m3 行 / 此前已软删成员行 /
tier:vision 三个现役成员 / minimax_m3.1-flash 与 minimax-m4 的价行与成员关系。

用法:
    python db/migrations/2026_12_22_v6x_minimax_m3_retire_vision_light.py            # dry-run
    python db/migrations/2026_12_22_v6x_minimax_m3_retire_vision_light.py --apply    # 实际执行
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

VISION_GROUP_ID = "tier:vision"
VL_GROUP_ID = "tier:vision-light"
BALANCED_GROUP_ID = "tier:balanced"
OLD_MODEL = "minimax-m3"
OLD_CHANNEL = "minimax_compat"
NEW_MODEL = "qwen3.8-27b"
NEW_RAW = "Qwen/Qwen3.8-27B"
NEW_CHANNEL = "modelscope_inference"
NEW_PRIORITY = 110
QNEW_CTX = 262144
REMOVED_BY = "2026_12_22_v6x_minimax_m3_retire_vision_light.py"
REVIEWED_BY = "vision-light-retired"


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
    blockers: list[str] = []
    refs = conn.execute(
        "SELECT group_id FROM model_groups WHERE fallback_group = ?",
        (VL_GROUP_ID,),
    ).fetchall()
    unexpected = [r["group_id"] for r in refs if r["group_id"] != VISION_GROUP_ID]
    if unexpected:
        blockers.append(
            "以下组的 fallback_group 指向 " + VL_GROUP_ID + ": "
            + ", ".join(unexpected) + " — 先改它们的回退目标")
    ch = conn.execute(
        "SELECT id FROM channels WHERE name = ?", (NEW_CHANNEL,)
    ).fetchone()
    if ch is None:
        blockers.append(f"渠道 {NEW_CHANNEL} 不存在 — 无法补位 {NEW_MODEL}")
    return blockers


def run(conn: sqlite3.Connection, apply: bool) -> dict:
    conn.row_factory = sqlite3.Row
    now = _now()
    stats = {
        "vision_fallback_updated": False,
        "vl_member_ids": [],
        "old_balanced_member_ids": [],
        "new_member_inserted": False,
        "suggestion_ids": [],
        "vl_group_deleted": False,
        "registry_changed": False,
        "price_deleted_ids": [],
        "price_inserted": [],
        "api_key_updated_ids": [],
    }

    # ============ 1. tier:vision fallback → NULL; 成员软删; 删组 ============
    print("\n=== 1. model_groups: tier:vision fallback→NULL / 删除 tier:vision-light ===")
    vgrp = conn.execute(
        "SELECT group_id, fallback_group FROM model_groups WHERE group_id = ?",
        (VISION_GROUP_ID,),
    ).fetchone()
    if vgrp is None:
        print(f"  [WARN] {VISION_GROUP_ID} 组不存在 (跳过 fallback 调整)")
    elif vgrp["fallback_group"] == VL_GROUP_ID:
        print(f"  [TO-UPDATE] {VISION_GROUP_ID}.fallback_group: {VL_GROUP_ID!r} → NULL (预退役, 不静默降级)")
        stats["vision_fallback_updated"] = True
        if apply:
            conn.execute(
                "UPDATE model_groups SET fallback_group = NULL WHERE group_id = ?",
                (VISION_GROUP_ID,),
            )
    else:
        print(f"  [OK] {VISION_GROUP_ID}.fallback_group = {vgrp['fallback_group']!r}")

    print("\n=== 1b. tier:vision-light 现役成员软删 ===")
    members = conn.execute(
        "SELECT id, model_id, priority FROM model_group_members "
        "WHERE group_id = ? AND is_active = 1 ORDER BY priority",
        (VL_GROUP_ID,),
    ).fetchall()
    if not members:
        print("  [OK] 无现役成员")
    for m in members:
        print(f"  [TO-SOFT-DELETE] id={m['id']} model={m['model_id']} priority={m['priority']}")
        stats["vl_member_ids"].append(m["id"])
        if apply:
            conn.execute(
                "UPDATE model_group_members SET is_active = 0, removed_at = ?, "
                "removed_reason = ?, removed_by = ? WHERE id = ?",
                (now, "group_retired", REMOVED_BY, m["id"]),
            )

    print("\n=== 1c. 未闭环的 remove_from_group 建议 (tier:vision-light) ===")
    sug_rows = conn.execute(
        "SELECT id, model_id, status, suggested_value, current_value, based_on "
        "FROM model_change_suggestions "
        "WHERE change_type = 'remove_from_group' AND status IN ('pending', 'approved')",
    ).fetchall()
    hit = 0
    for r in sug_rows:
        if _target_group(r) != VL_GROUP_ID:
            continue
        hit += 1
        print(f"  [TO-CLOSE] id={r['id']} model={r['model_id']} status={r['status']} → applied")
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
                    "applied_at = ? WHERE id = ?", (now, r["id"]),
                )
    if not hit:
        print("  [OK] 无未闭环建议")

    print("\n=== 1d. model_groups 删除 tier:vision-light ===")
    grp = conn.execute(
        "SELECT * FROM model_groups WHERE group_id = ?", (VL_GROUP_ID,)
    ).fetchone()
    if grp is None:
        print("  [OK] 组不存在 (已退役)")
    else:
        print("  [TO-DELETE] 定义 (回滚用):")
        for key in grp.keys():
            print("      ", key, "=", grp[key])
        if apply:
            n_active = conn.execute(
                "SELECT COUNT(*) FROM model_group_members WHERE group_id = ? AND is_active = 1",
                (VL_GROUP_ID,),
            ).fetchone()[0]
            if n_active:
                print("  [FAIL] 仍有", n_active, "个现役成员, 中止")
                conn.rollback()
                raise SystemExit(2)
            conn.execute("DELETE FROM model_groups WHERE group_id = ?", (VL_GROUP_ID,))
            stats["vl_group_deleted"] = True

    # ============ 2. tier:balanced: m3 软删 + qwen3.8-27b 补位 ============
    print("\n=== 2. model_group_members: balanced m3 软删 + qwen3.8-27b 补位 ===")
    old_rows = conn.execute(
        "SELECT id, model_id, priority FROM model_group_members "
        "WHERE group_id = ? AND model_id = ? AND is_active = 1",
        (BALANCED_GROUP_ID, OLD_MODEL),
    ).fetchall()
    if not old_rows:
        print(f"  [OK] {BALANCED_GROUP_ID}/{OLD_MODEL} 无现役行 (已软删)")
    for r in old_rows:
        print(f"  [TO-SOFT-DELETE] id={r['id']} model={r['model_id']} priority={r['priority']}")
        stats["old_balanced_member_ids"].append(r["id"])
        if apply:
            conn.execute(
                "UPDATE model_group_members SET is_active = 0, removed_at = ?, "
                "removed_reason = ?, removed_by = ? WHERE id = ?",
                (now, "model_retired", REMOVED_BY, r["id"]),
            )

    new_row = conn.execute(
        "SELECT id, is_active, priority FROM model_group_members "
        "WHERE group_id = ? AND model_id = ?",
        (BALANCED_GROUP_ID, NEW_MODEL),
    ).fetchone()
    if new_row is None:
        print(f"  [TO-INSERT] {BALANCED_GROUP_ID}/{NEW_MODEL} priority={NEW_PRIORITY}")
        stats["new_member_inserted"] = True
        if apply:
            conn.execute(
                "INSERT INTO model_group_members "
                "(group_id, model_id, priority, weight, max_cost_ratio, added_by, created_at, is_active) "
                "VALUES (?, ?, ?, 1.0, NULL, 'manual', ?, 1)",
                (BALANCED_GROUP_ID, NEW_MODEL, NEW_PRIORITY, now),
            )
    elif new_row["is_active"] == 1:
        print(f"  [OK] {BALANCED_GROUP_ID}/{NEW_MODEL} 已是现役成员 (priority={new_row['priority']})")
    else:
        print(f"  [TO-REVIVE] {BALANCED_GROUP_ID}/{NEW_MODEL} 软删行 id={new_row['id']} → 复活 priority={NEW_PRIORITY}")
        stats["new_member_inserted"] = True
        if apply:
            conn.execute(
                "UPDATE model_group_members SET is_active = 1, priority = ?, "
                "removed_at = NULL, removed_reason = NULL, removed_by = NULL WHERE id = ?",
                (NEW_PRIORITY, new_row["id"]),
            )

    # ============ 3. model_registry ============
    print("\n=== 3. model_registry: minimax-m3 deprecated + qwen3.8-27b ===")
    m3 = conn.execute(
        "SELECT id, status FROM model_registry WHERE model_id = ?", (OLD_MODEL,)
    ).fetchone()
    if m3 is None:
        print(f"  [WARN] {OLD_MODEL} 无 registry 行")
    elif m3["status"] == "deprecated":
        print(f"  [OK] {OLD_MODEL} 已是 deprecated")
    else:
        print(f"  [TO-UPDATE] {OLD_MODEL}: status {m3['status']!r} → 'deprecated'")
        stats["registry_changed"] = True
        if apply:
            conn.execute(
                "UPDATE model_registry SET status = 'deprecated', updated_at = ? WHERE id = ?",
                (now, m3["id"]),
            )

    q_row = conn.execute(
        "SELECT id, tier, modality, status FROM model_registry WHERE model_id = ?",
        (NEW_MODEL,),
    ).fetchone()
    if q_row is None:
        print(f"  [TO-INSERT] {NEW_MODEL} (family=qwen T2/text/active, ctx={QNEW_CTX}, capabilities=['general'])")
        stats["registry_changed"] = True
        if apply:
            conn.execute(
                "INSERT INTO model_registry "
                "(model_id, family, display_name, tier, capabilities, context_length, "
                "modality, is_open_source, release_date, status, notes, created_at, updated_at) "
                "VALUES (?, 'qwen', 'Qwen3.8 27B', 'T2', ?, ?, 'text', 0, '2026-12', 'active', ?, ?, ?)",
                (NEW_MODEL, json.dumps(["general"]), QNEW_CTX,
                 "2026-12-22 MiniMax M3 订阅下线 → tier:balanced 补位 (modelscope 0 元供给); "
                 "原生 262K ctx", now, now),
            )
    else:
        print(f"  [OK] {NEW_MODEL} registry 行已存在 (tier={q_row['tier']} modality={q_row['modality']} status={q_row['status']})")

    # ============ 4. price_snapshots ============
    print("\n=== 4. price_snapshots: 删 minimax-m3 / 新增 modelscope qwen3.8-27b ===")
    old_ch = conn.execute(
        "SELECT id FROM channels WHERE name = ?", (OLD_CHANNEL,)
    ).fetchone()
    if old_ch is None:
        print(f"  [WARN] 渠道 {OLD_CHANNEL} 不存在")
    else:
        old_prices = conn.execute(
            "SELECT id, model, raw_model_id FROM price_snapshots "
            "WHERE channel_id = ? AND model = ?",
            (old_ch["id"], OLD_MODEL),
        ).fetchall()
        if not old_prices:
            print(f"  [OK] {OLD_CHANNEL} 无 {OLD_MODEL} 价行")
        for r in old_prices:
            print(f"  [TO-DELETE] id={r['id']} channel={OLD_CHANNEL} model={r['model']} raw={r['raw_model_id']}")
            stats["price_deleted_ids"].append(r["id"])
            if apply:
                conn.execute("DELETE FROM price_snapshots WHERE id = ?", (r["id"],))

    new_ch = conn.execute(
        "SELECT id FROM channels WHERE name = ?", (NEW_CHANNEL,)
    ).fetchone()
    if new_ch is None:
        print(f"  [FAIL] 渠道 {NEW_CHANNEL} 不存在")
    else:
        specs = [(NEW_MODEL, NEW_RAW, "规范行"), (NEW_RAW, NEW_RAW, "raw 直连行")]
        for model, raw, label in specs:
            exists = conn.execute(
                "SELECT id FROM price_snapshots WHERE channel_id = ? AND model = ? "
                "AND price_type = 'normal' AND time_range = '全天'",
                (new_ch["id"], model),
            ).fetchone()
            if exists:
                print(f"  [OK] {NEW_CHANNEL} {label}已存在 id={exists['id']} model={model}")
                continue
            print(f"  [TO-INSERT] {NEW_CHANNEL} {label}: model={model} raw={raw} 0.0/0.0")
            stats["price_inserted"].append(model)
            if apply:
                conn.execute(
                    "INSERT INTO price_snapshots "
                    "(channel_id, model, price_type, time_range, input_price, output_price, "
                    "unit, source, created_at, raw_model_id, currency) "
                    "VALUES (?, ?, 'normal', '全天', 0.0, 0.0, '元/百万tokens', "
                    "'manual', ?, ?, 'CNY')",
                    (new_ch["id"], model, now, raw),
                )

    # ============ 5. api_keys.allowed_groups 清理 ============
    print("\n=== 5. api_keys.allowed_groups 清理 tier:vision-light ===")
    keys = conn.execute(
        "SELECT id, label, allowed_groups FROM api_keys WHERE allowed_groups IS NOT NULL"
    ).fetchall()
    cleaned = 0
    for k in keys:
        try:
            groups = json.loads(k["allowed_groups"])
        except (TypeError, ValueError):
            continue
        if not isinstance(groups, list) or VL_GROUP_ID not in groups:
            continue
        cleaned += 1
        new_groups = [g for g in groups if g != VL_GROUP_ID]
        print(f"  [TO-UPDATE] key id={k['id']} label={k['label']!r}: {groups} → {new_groups}")
        stats["api_key_updated_ids"].append(k["id"])
        if apply:
            conn.execute(
                "UPDATE api_keys SET allowed_groups = ?, updated_at = ? WHERE id = ?",
                (json.dumps(new_groups, ensure_ascii=False), now, k["id"]),
            )
    if not cleaned:
        print("  [OK] 无 key 引用 tier:vision-light")

    return stats


def _print_rollback(stats: dict) -> None:
    print("\n=== 回滚 SQL (如需恢复) ===")
    if stats["vision_fallback_updated"]:
        print("UPDATE model_groups SET fallback_group='tier:vision-light' WHERE group_id='tier:vision';")
    if stats["vl_member_ids"]:
        print("UPDATE model_group_members SET is_active=1, removed_at=NULL, removed_reason=NULL, removed_by=NULL "
              "WHERE id IN (" + ", ".join(str(i) for i in stats["vl_member_ids"]) + ");")
    if stats["old_balanced_member_ids"]:
        print("UPDATE model_group_members SET is_active=1, removed_at=NULL, removed_reason=NULL, removed_by=NULL "
              "WHERE id IN (" + ", ".join(str(i) for i in stats["old_balanced_member_ids"]) + ");")
    if stats["new_member_inserted"]:
        print(f"UPDATE model_group_members SET is_active=0, removed_at=datetime('now','localtime'), "
              f"removed_reason='rollback', removed_by='rollback' WHERE group_id='{BALANCED_GROUP_ID}' AND model_id='{NEW_MODEL}';")
    if stats["vl_group_deleted"]:
        print("INSERT INTO model_groups (group_id, display_name, tier, capabilities, min_context, "
              "require_vision, strategy, fallback_group, enabled, sort_order) "
              "VALUES ('tier:vision-light', '轻量视觉组', NULL, NULL, 0, 1, 'cheapest', 'tier:light', 1, 26);")
    if stats["registry_changed"]:
        print("UPDATE model_registry SET status='active' WHERE model_id='minimax-m3';")
        print("DELETE FROM model_registry WHERE model_id='qwen3.8-27b';")
    if stats["price_deleted_ids"]:
        print("-- 已删 minimax-m3 价行需按备份恢复 (minimax_compat/minimax-m3 0/0，原 id="
              + ",".join(str(i) for i in stats["price_deleted_ids"]) + ")")
    if stats["price_inserted"]:
        print("DELETE FROM price_snapshots WHERE channel_id=(SELECT id FROM channels WHERE name='modelscope_inference') "
              "AND model IN ('qwen3.8-27b','Qwen/Qwen3.8-27B');")
    if stats["api_key_updated_ids"]:
        print("-- api_keys.allowed_groups 需手工加回 tier:vision-light: key ids="
              + ",".join(str(i) for i in stats["api_key_updated_ids"]))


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

    if args.apply:
        conn.execute("BEGIN IMMEDIATE")
    try:
        stats = run(conn, args.apply)
    except SystemExit:
        raise
    if args.apply:
        conn.commit()
        _print_rollback(stats)
    conn.close()
    print("\n完成 (dry-run, 未修改)" if not args.apply else "\n完成 (已执行)")


if __name__ == "__main__":
    main()
