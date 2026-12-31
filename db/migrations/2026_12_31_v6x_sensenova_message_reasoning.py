"""V6.x (2026-12-31): channels 加 sanitize_message_reasoning 列 + sensenova 置 1

背景 (生产实录, 2026-12-31 10:49~11:29):
- sensenova-6.9-flash 对 assistant 消息同时带 reasoning + reasoning_content 返
  400 "inference request is invalid" (双账号直探复现: 单独任一字段 200, 双字段 400)
- Hermes agent (A2A peer, key_id=1) 历史正是双字段形态 → 首轮 200, 第二轮起整轮 400
- 修复 = proxy 转发前删除并存的非标准 reasoning 字段 (保留 reasoning_content)

本改动:
1. ALTER channels ADD sanitize_message_reasoning INTEGER NOT NULL DEFAULT 0
   (ORM 侧 schema_align 也会自动补列, 本脚本做幂等兜底)
2. UPDATE channels SET sanitize_message_reasoning = 1 WHERE name = 'sensenova_official'

用法:
    python db/migrations/2026_12_31_v6x_sensenova_message_reasoning.py            # dry-run
    python db/migrations/2026_12_31_v6x_sensenova_message_reasoning.py --apply   # 实际迁移
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent.parent
sys.path.insert(0, str(ROOT))

TARGET_CHANNEL = "sensenova_official"


def get_db_path() -> str:
    import config
    db_path = config.settings.db_path
    if db_path == ":memory:":
        return "/tmp/test_aimc.db"
    return db_path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    db_path = get_db_path()
    print(f"db path: {db_path}")

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    existing = conn.execute(
        "SELECT name FROM pragma_table_info('channels') "
        "WHERE name = 'sanitize_message_reasoning'"
    ).fetchone()
    row = conn.execute(
        "SELECT name FROM channels WHERE name = ?",
        (TARGET_CHANNEL,),
    ).fetchone()
    if not row:
        print(f"[WARN] 渠道 {TARGET_CHANNEL} 不存在, 无需操作")
        conn.close()
        return
    cur_flag = None
    if existing:
        cur_flag = conn.execute(
            "SELECT sanitize_message_reasoning FROM channels WHERE name = ?",
            (TARGET_CHANNEL,),
        ).fetchone()[0]

    print(f"  [TO-CHECK] 列存在={bool(existing)} "
          f"{TARGET_CHANNEL}.sanitize_message_reasoning={cur_flag}")
    if not args.apply:
        print("\n[DRY-RUN] 加 --apply 才执行")
        conn.close()
        return

    conn.execute("BEGIN")
    if not existing:
        conn.execute(
            "ALTER TABLE channels ADD COLUMN sanitize_message_reasoning "
            "INTEGER NOT NULL DEFAULT 0"
        )
        print("  [OK] ALTER channels ADD sanitize_message_reasoning INTEGER NOT NULL DEFAULT 0")
    conn.execute(
        "UPDATE channels SET sanitize_message_reasoning = 1 WHERE name = ?",
        (TARGET_CHANNEL,),
    )
    print(f"  [OK] {TARGET_CHANNEL} sanitize_message_reasoning → 1")
    conn.execute("COMMIT")
    print("\n[OK] 迁移完成")
    conn.close()


if __name__ == "__main__":
    main()
