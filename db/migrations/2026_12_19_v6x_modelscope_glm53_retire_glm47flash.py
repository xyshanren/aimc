"""V6.x migration: modelscope 退役 GLM-5.3-Flash + 新增 GLM-4.7-Flash 0 元供给 (2026-12-19)

背景 (生产直探实证):
- 2026-12-19向上游 GET /v1/models (43 模型) 确认: ZhipuAI/GLM-5.3-Flash 已下架,
  GLM 族仅剩 ZhipuAI/GLM-4.7-Flash / ZhipuAI/GLM-5.2; 对 old id 推理返回
  503 "No available workers (all circuits open or unhealthy)" (不是 404, 但已不可用)。
  → 清理 modelscope_inference 渠道的 glm-5.3-flash 规范行 + raw 行。
    只删 raw_model_id=ZhipuAI/GLM-5.3-Flash 的行, **不碰其他渠道**的 glm-5.3-flash
    (glm_bigmodel / siliconflow / taotoken 仍在供给, tier:strong/tier:vision 继续可用)。
- GLM-4.7-Flash 仍在 tier:light 组 (priority 130), 且 modelscope /v1/models 仍在架
  (ZhipuAI/GLM-4.7-Flash) → 给该模型补 modelscope 0 元渠道 (规范行 + raw 直连行)。
  注: GLM-5.2 过于老旧, 本次不补组位/不新增。

改动 (幂等, 仅 modelscope_inference 渠道):
1. DELETE 规范行 model=glm-5.3-flash raw_model_id=ZhipuAI/GLM-5.3-Flash
2. DELETE raw 行 model=ZhipuAI/GLM-5.3-Flash
3. INSERT 规范行 model=glm-4.7-flash raw_model_id=ZhipuAI/GLM-4.7-Flash (0/0)
4. INSERT raw 行 model=ZhipuAI/GLM-4.7-Flash raw_model_id=同名 (直连入口)

用法:
    python db/migrations/2026_12_19_v6x_modelscope_glm53_retire_glm47flash.py            # dry-run
    python db/migrations/2026_12_19_v6x_modelscope_glm53_retire_glm47flash.py --apply   # 实际执行
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent.parent
sys.path.insert(0, str(ROOT))

OLD_RAW = "ZhipuAI/GLM-5.3-Flash"
OLD_CANON = "glm-5.3-flash"
NEW_RAW = "ZhipuAI/GLM-4.7-Flash"
NEW_CANON = "glm-4.7-flash"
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

    print("\n=== 1. GLM-5.3-Flash 退役检查 (仅 raw_model_id=ZhipuAI/GLM-5.3-Flash) ===")
    old_rows = list(conn.execute(
        "SELECT id, model, raw_model_id FROM price_snapshots "
        "WHERE channel_id = ? AND model IN (?, ?) "
        "AND raw_model_id = ? ORDER BY id",
        (channel_id, OLD_CANON, OLD_RAW, OLD_RAW),
    ))
    if old_rows:
        for r in old_rows:
            print(f"  [TO-DELETE] id={r['id']} model={r['model']} raw={r['raw_model_id']}")
    else:
        print(f"  [NONE] 无行 model={OLD_CANON}/{OLD_RAW} (已清理)")

    print("\n=== 2. GLM-4.7-Flash 供给行检查 ===")
    canon = conn.execute(
        "SELECT id FROM price_snapshots WHERE channel_id = ? AND model = ?",
        (channel_id, NEW_CANON),
    ).fetchone()
    raw_row = conn.execute(
        "SELECT id FROM price_snapshots WHERE channel_id = ? AND model = ?",
        (channel_id, NEW_RAW),
    ).fetchone()
    need_canon = canon is None
    need_raw = raw_row is None
    if canon:
        print(f"  [OK] 规范行已存在 id={canon['id']}")
    else:
        print(f"  [TO-INSERT] 规范行 model={NEW_CANON} raw_model_id={NEW_RAW} (0.0/0.0)")
    if raw_row:
        print(f"  [OK] raw 行已存在 id={raw_row['id']}")
    else:
        print(f"  [TO-INSERT] raw 行 model={NEW_RAW} raw_model_id={NEW_RAW} (直连入口, 0.0/0.0)")

    if not old_rows and not need_canon and not need_raw:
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
        for r in old_rows:
            conn.execute("DELETE FROM price_snapshots WHERE id = ?", (r["id"],))
            print(f"  [OK] 删除退役行 id={r['id']} model={r['model']}")
        if need_canon:
            conn.execute(
                "INSERT INTO price_snapshots "
                "(channel_id, model, price_type, time_range, input_price, output_price, "
                "unit, source, created_at, raw_model_id, currency) "
                "VALUES (?, ?, 'normal', '全天', 0.0, 0.0, '元/百万tokens', "
                "'manual', datetime('now','localtime'), ?, 'CNY')",
                (channel_id, NEW_CANON, NEW_RAW),
            )
            print(f"  [OK] 规范行入库: {NEW_CANON} -> {NEW_RAW}")
        if need_raw:
            conn.execute(
                "INSERT INTO price_snapshots "
                "(channel_id, model, price_type, time_range, input_price, output_price, "
                "unit, source, created_at, raw_model_id, currency) "
                "VALUES (?, ?, 'normal', '全天', 0.0, 0.0, '元/百万tokens', "
                "'manual', datetime('now','localtime'), ?, 'CNY')",
                (channel_id, NEW_RAW, NEW_RAW),
            )
            print(f"  [OK] raw 行入库: {NEW_RAW} (直连入口)")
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
        (OLD_CANON, channel_id),
    ):
        print(f"  ch={r['channel_id']} {r['name']:24s} id={r['id']:4d} model={r['model']} raw={r['raw_model_id']}")

    conn.close()


if __name__ == "__main__":
    main()
