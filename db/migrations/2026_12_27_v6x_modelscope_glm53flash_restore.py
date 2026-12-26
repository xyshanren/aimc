"""V6.x migration: modelscope 恢复 GLM-5.3-Flash 0 元供给 (2026-12-27)

背景 (生产直探实证, 2026-12-27):
- 2026-12-19 上游曾下架 ZhipuAI/GLM-5.3-Flash (推理 503 no workers) 并清理了
  modelscope_inference 渠道的两条价行 (迁移 2026_12_19_v6x_modelscope_glm53_retire_glm47flash.py)。
- 2026-12-27 用生产 modelscope_01 密钥直探: ZhipuAI/GLM-5.3-Flash 推理恢复 200
  (:auto 也 200); 其余旗舰 (GLM-5.4 / GLM-5.3 / Kimi-K3.1-Pro / Kimi-K3) 仍
  400 "has no provider supported", DeepSeek-V4.1-Flash-1214 持续 429 过载 (暂不动),
  DeepSeek-V4.1-Flash-1017 仍 200。
- glm-5.3-flash 是 T1 multimodal (tier:strong 120 / tier:vision 100 / tier:code 130),
  恢复 modelscope 0 元供给 = 增加免费车道; 只动 modelscope_inference 渠道,
  不碰其他渠道的 glm-5.3-flash (glm_bigmodel / siliconflow / taotoken 仍在供给)。

改动 (幂等, 仅 modelscope_inference 渠道):
1. INSERT 规范行 model=glm-5.3-flash raw_model_id=ZhipuAI/GLM-5.3-Flash (0/0)
2. INSERT raw 行 model=ZhipuAI/GLM-5.3-Flash raw_model_id=同名 (直连入口)

用法:
    python db/migrations/2026_12_27_v6x_modelscope_glm53flash_restore.py            # dry-run
    python db/migrations/2026_12_27_v6x_modelscope_glm53flash_restore.py --apply   # 实际执行
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent.parent
sys.path.insert(0, str(ROOT))

RAW = "ZhipuAI/GLM-5.3-Flash"
CANON = "glm-5.3-flash"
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

    print("\n=== GLM-5.3-Flash 供给行检查 ===")
    canon = conn.execute(
        "SELECT id, raw_model_id FROM price_snapshots "
        "WHERE channel_id = ? AND model = ?",
        (channel_id, CANON),
    ).fetchone()
    raw_row = conn.execute(
        "SELECT id, raw_model_id FROM price_snapshots "
        "WHERE channel_id = ? AND model = ?",
        (channel_id, RAW),
    ).fetchone()
    need_canon = canon is None
    need_raw = raw_row is None
    if canon:
        print(f"  [OK] 规范行已存在 id={canon['id']} raw={canon['raw_model_id']}")
    else:
        print(f"  [TO-INSERT] 规范行 model={CANON} raw_model_id={RAW} (0.0/0.0)")
    if raw_row:
        print(f"  [OK] raw 行已存在 id={raw_row['id']} raw={raw_row['raw_model_id']}")
    else:
        print(f"  [TO-INSERT] raw 行 model={RAW} raw_model_id={RAW} (直连入口, 0.0/0.0)")

    if not need_canon and not need_raw:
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
        if need_canon:
            conn.execute(
                "INSERT INTO price_snapshots "
                "(channel_id, model, price_type, time_range, input_price, output_price, "
                "unit, source, created_at, raw_model_id, currency) "
                "VALUES (?, ?, 'normal', '全天', 0.0, 0.0, '元/百万tokens', "
                "'manual', datetime('now','localtime'), ?, 'CNY')",
                (channel_id, CANON, RAW),
            )
            print(f"  [OK] 规范行入库: {CANON} -> {RAW}")
        if need_raw:
            conn.execute(
                "INSERT INTO price_snapshots "
                "(channel_id, model, price_type, time_range, input_price, output_price, "
                "unit, source, created_at, raw_model_id, currency) "
                "VALUES (?, ?, 'normal', '全天', 0.0, 0.0, '元/百万tokens', "
                "'manual', datetime('now','localtime'), ?, 'CNY')",
                (channel_id, RAW, RAW),
            )
            print(f"  [OK] raw 行入库: {RAW} (直连入口)")
        conn.execute("COMMIT")
        print("\n[OK] 迁移完成")
    except Exception as e:
        conn.execute("ROLLBACK")
        print(f"[FAIL] 迁移失败: {e}")
        raise

    print("\n=== 迁移后 modelscope 价行 ===")
    for r in conn.execute(
        "SELECT ps.id, ps.model, ps.raw_model_id FROM price_snapshots ps "
        "WHERE ps.channel_id = ? ORDER BY ps.id",
        (channel_id,),
    ):
        print(f"  id={r['id']:4d} model={r['model']:42s} raw={r['raw_model_id']}")

    print("\n=== 其他渠道 glm-5.3-flash 价行 (应保持不变) ===")
    for r in conn.execute(
        "SELECT ps.channel_id, c.name, ps.id, ps.model, ps.raw_model_id "
        "FROM price_snapshots ps JOIN channels c ON c.id = ps.channel_id "
        "WHERE ps.model = ? AND ps.channel_id != ? ORDER BY ps.channel_id, ps.id",
        (CANON, channel_id),
    ):
        print(f"  ch={r['channel_id']} {r['name']:24s} id={r['id']:4d} model={r['model']} raw={r['raw_model_id']}")

    conn.close()


if __name__ == "__main__":
    main()
