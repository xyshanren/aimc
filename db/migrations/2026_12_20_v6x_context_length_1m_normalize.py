"""V6.x migration: 统一 1M 上下文表示 + 修正 qwen3-vl / glm 上下文长度 (2026-12-20)

背景:
- qwen3-vl 系列 4 个 chat 模型 registry 仍是旧值 32768；SiliconFlow 定价页
  contextLen=262144、ModelScope Qwen3-VL-30B-A3B-Thinking 模型卡注明
  Native 256K (262144)。
- glm-5.2 / glm-5.3 / glm-5.3-flash registry 仍是 128000；智谱官方文档
  (docs.bigmodel.cn/cn/guide/start/model-overview) 标称 1M，且 ModelScope
  config.json max_position_embeddings=1048576（GLM-5.2/5.3/5.3-Flash 均如此）。
- "1M" 统一表示约定: 使用 1048576 (2^20)，与模型 config.json
  max_position_embeddings / SiliconFlow 定价页 contextLen 一致：
    * GLM-5.2/5.3/5.3-Flash (ModelScope config.json) = 1048576
    * DeepSeek-V4-Pro/V4.1-Flash (ModelScope config.json) = 1048576
    * Kimi-K3 (ModelScope config.json) = 1048576
    * Step-5-Preview (ModelScope config.json) = 1048576
    * GLM-5.4 / MiniMax-M3/M3.1-Flash/M4 / Kimi-K3.1-Pro 等标称 1M 模型统一 1048576
  现有 registry 中 10 个 1000000 行同步归一为 1048576。

迁移内容 (幂等，仅在值不等于目标值时 UPDATE):
1. qwen3-vl-32b-instruct / 32b-thinking / 30b-a3b-thinking / 8b-instruct -> 262144
2. glm-5.2 / glm-5.3 / glm-5.3-flash -> 1048576
3. 所有 context_length=1000000 的模型 -> 1048576
4. deepseek-v4-flash (deprecated) 128000 -> 1048576 (对齐官方 1M)

用法:
    python db/migrations/2026_12_20_v6x_context_length_1m_normalize.py            # dry-run
    python db/migrations/2026_12_20_v6x_context_length_1m_normalize.py --apply   # 实际执行
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent.parent
sys.path.insert(0, str(ROOT))

ONE_M = 1048576

EXPLICIT_UPDATES = {
    # qwen3-vl chat 系列 (SF 定价页 / ModelScope 模型卡 256K)
    "qwen3-vl-32b-instruct": 262144,
    "qwen3-vl-32b-thinking": 262144,
    "qwen3-vl-30b-a3b-thinking": 262144,
    "qwen3-vl-8b-instruct": 262144,
    # glm 5.x 系列 (智谱官方 1M / ModelScope config 1048576)
    "glm-5.2": ONE_M,
    "glm-5.3": ONE_M,
    "glm-5.3-flash": ONE_M,
    # deprecated 但上下文为 1M (官方 / catalog 1048576)
    "deepseek-v4-flash": ONE_M,
}

# 所有现有 1000000 行统一归一为 1048576
NORMALIZE_FROM = 1000000
NORMALIZE_TO = ONE_M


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

    rows = {
        r["model_id"]: r["context_length"]
        for r in conn.execute("SELECT model_id, context_length FROM model_registry")
    }

    updates = []  # (model_id, old, new, reason)
    for model_id, target in EXPLICIT_UPDATES.items():
        if model_id not in rows:
            print(f"  [SKIP] registry 无行: {model_id}")
            continue
        old = rows[model_id]
        if old != target:
            updates.append((model_id, old, target, "explicit"))
    for model_id, old in rows.items():
        if old == NORMALIZE_FROM:
            if any(u[0] == model_id for u in updates):
                continue
            updates.append((model_id, old, NORMALIZE_TO, "normalize_1M"))

    if not updates:
        print("\n[OK] 无需变更")
        conn.close()
        return

    print(f"\n=== 待更新: {len(updates)} 个 ===")
    for model_id, old, new, reason in sorted(updates, key=lambda x: (x[3], x[0])):
        print(f"  {model_id:30s} {str(old):>8s} -> {new:8d}  ({reason})")

    if not args.apply:
        print("\n[DRY-RUN] 加 --apply 才执行")
        conn.close()
        return

    print("\n[APPLY] 开始更新...")
    try:
        conn.execute("BEGIN IMMEDIATE")
        for model_id, old, new, reason in updates:
            conn.execute(
                "UPDATE model_registry SET context_length = ? WHERE model_id = ?",
                (new, model_id),
            )
            print(f"  [OK] {model_id}: {old} -> {new}")
        conn.commit()
        print(f"\n[OK] 更新完成: {len(updates)} 个")
    except Exception as e:
        conn.rollback()
        print(f"[FAIL] 回滚: {e}")
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    main()
