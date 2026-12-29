"""V6.x migration: 清理 modelscope 无效候选 GLM-4.7-Flash (2026-12-30)

背景 (生产直探实证):
- 2026-12-19 迁移给 modelscope 接入 ZhipuAI/GLM-4.7-Flash 0 元供给 (规范行 + raw 行)。
- 2026-12-30 复验: GET /v1/models 仍列出该 id, 但同账号调 GLM-5.3-Flash 立即 200,
  而 GLM-4.7-Flash 持续 429 (code 1302 "您的账户已达到速率限制" / "insufficient
  balance" / "We have to rate limit you for model ..."); 生产 usage_logs 全历史
  5 次请求全部失败 (0 次 200) → 模型虽在列表但该账号无可用供给, 属无效候选。
- 只删 modelscope_inference 渠道的 glm-4.7-flash 价行 (规范行 + raw 行),
  **不碰其他渠道**的 glm-4.7-flash (glm_bigmodel 正常供给, tier:light 组继续可用)。

用法:
    python db/migrations/2026_12_30_v6x_modelscope_drop_glm47flash.py            # dry-run
    python db/migrations/2026_12_30_v6x_modelscope_drop_glm47flash.py --apply   # 实际执行
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent.parent
sys.path.insert(0, str(ROOT))

CANON = "glm-4.7-flash"
RAW = "ZhipuAI/GLM-4.7-Flash"
CHANNEL_NAME = "modelscope_inference"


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

    ch_row = conn.execute(
        "SELECT id, name FROM channels WHERE name = ?", (CHANNEL_NAME,)
    ).fetchone()
    if not ch_row:
        print(f"[FAIL] {CHANNEL_NAME} 渠道不存在, 中止")
        conn.close()
        return
    channel_id = ch_row["id"]
    print(f"channel: id={channel_id} name={ch_row['name']}")

    print("\n=== GLM-4.7-Flash 无效候选检查 (仅 modelscope_inference) ===")
    rows = list(conn.execute(
        "SELECT id, model, raw_model_id, input_price, output_price "
        "FROM price_snapshots WHERE channel_id = ? AND ("
        " model IN (?, ?) OR raw_model_id = ?) ORDER BY id",
        (channel_id, CANON, RAW, RAW),
    ))
    if rows:
        for r in rows:
            print(
                f"  [TO-DELETE] id={r['id']} model={r['model']} "
                f"raw={r['raw_model_id']} price={r['input_price']}/{r['output_price']}"
            )
    else:
        print(f"  [NONE] 无行 model={CANON}/{RAW} (已清理)")

    if not rows:
        print("\n[OK] 数据已就绪, 无需操作")
        conn.close()
        return

    if not args.apply:
        print("\n[DRY-RUN] 加 --apply 才执行")
        conn.close()
        return

    print("\n[APPLY] 开始迁移...")
    try:
        conn.execute("BEGIN IMMEDIATE")
        for r in rows:
            conn.execute("DELETE FROM price_snapshots WHERE id = ?", (r["id"],))
            print(f"  [OK] 删除无效候选行 id={r['id']} model={r['model']}")
        conn.commit()
        print("\n[OK] 迁移完成")
    except Exception as e:
        conn.rollback()
        print(f"\n[FAIL] 迁移失败, 已回滚: {e}")
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    main()
