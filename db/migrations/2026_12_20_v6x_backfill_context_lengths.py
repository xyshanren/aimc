"""V6.x migration: 补齐 model_registry.context_length 缺失元数据 (2026-12-20)

背景:
- 生产 model_registry 92 个 active 模型里 71 个 context_length 为空，
  agent 配置模型时从 /v1/models?include_models=true 拿不到上下文长度。
- 本批按优先级补 56 个模型（仅填空，不覆盖已有值）：
  P0 路由组成员: 2 个 (tier:light 的 qwen3-8b / qwen3.5-4b)
  P1 T0/T1/T2 非组成员: 27 个
  P2 其他 (T3/T4): 27 个
- 剩余 15 个均为 image/audio/video 等非文本模型（SF 定价页 contextLen=0
  或无公开文本上下文），保持 NULL。

数据来源 (2026-12-20 快照):
- SiliconFlow 官方定价页 JSON (https://www.siliconflow.cn/pricing)
  `modelName` + `contextLen` 字段，经 raw_model_id / convert_sf_model_id 映射到规范名。
- Kimi 官方文档 (platform.kimi.com/docs/api/models-overview): K2.6 / K2.7 Code 256K。
- GLM 官方文档 (docs.bigmodel.cn/cn/guide/start/model-overview): GLM-5.1 200K。
- ModelScope 模型卡/config.json:
  Hunyuan-A13B-Instruct 256K、Nex-N2-Pro 262144、
  Qwen3.5-122B-A10B / 397B-A17B 262144。
- lora-qwen2.5-*: Qwen2.5-Instruct 基座上下文 (SF pricing 32768)。

用法:
    python db/migrations/2026_12_20_v6x_backfill_context_lengths.py            # dry-run
    python db/migrations/2026_12_20_v6x_backfill_context_lengths.py --apply   # 实际执行
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent.parent
sys.path.insert(0, str(ROOT))

CONTEXT_LENGTHS = {
    # --- P0: 路由组成员 ---
    "qwen3-8b": 131072,
    "qwen3.5-4b": 262144,
    # --- P1: T0/T1/T2 非组成员 ---
    "baai-bge-large-en-v1.5": 512,
    "baai-bge-large-zh-v1.5": 512,
    "baai-bge-m3": 8192,
    "baai-bge-reranker-v2-m3": 8192,
    "deepseek-ocr": 8192,
    "deepseek-r1": 163840,
    "deepseek-v3": 163840,
    "deepseek-v3.1-terminus": 163840,
    "deepseek-v3.2": 163840,
    "glm-4-32b-0414": 32768,
    "glm-4.5-air": 131072,
    "glm-5.1": 200000,
    "hunyuan-a13b-instruct": 262144,
    "kimi-k2.6": 262144,
    "kimi-k2.7-code": 262144,
    "longcat-2.0": 1048576,
    "lora-qwen2.5-14b-instruct": 32768,
    "lora-qwen2.5-32b-instruct": 32768,
    "lora-qwen2.5-72b-instruct": 32768,
    "lora-qwen2.5-7b-instruct": 32768,
    "nex-n2-pro": 262144,
    "qwen2.5-72b-instruct": 32768,
    "qwen2.5-72b-instruct-128k": 131072,
    "qwen3-embedding-0.6b": 32768,
    "qwen3-reranker-0.6b": 32768,
    "qwen3.5-122b-a10b": 262144,
    "qwen3.5-397b-a17b": 262144,
    # --- P2: 其他 T3/T4 ---
    "deepseek-r1-0528-qwen3-8b": 131072,
    "glm-4-9b-0414": 32768,
    "glm-z1-9b-0414": 131072,
    "hunyuan-mt-7b": 32768,
    "qwen2.5-14b-instruct": 32768,
    "qwen2.5-32b-instruct": 32768,
    "qwen2.5-7b-instruct": 32768,
    "qwen3-14b": 131072,
    "qwen3-30b-a3b-instruct-2507": 262144,
    "qwen3-32b": 131072,
    "qwen3-coder-30b-a3b-instruct": 262144,
    "qwen3-embedding-4b": 32768,
    "qwen3-embedding-8b": 32768,
    "qwen3-omni-30b-a3b-captioner": 65536,
    "qwen3-omni-30b-a3b-instruct": 65536,
    "qwen3-omni-30b-a3b-thinking": 65536,
    "qwen3-reranker-4b": 32768,
    "qwen3-reranker-8b": 32768,
    "qwen3-vl-30b-a3b-instruct": 262144,
    "qwen3-vl-8b-thinking": 262144,
    "qwen3-vl-embedding-8b": 32768,
    "qwen3-vl-reranker-8b": 32768,
    "qwen3.5-27b": 262144,
    "qwen3.5-35b-a3b": 262144,
    "qwen3.5-9b": 262144,
    "qwen3.6-27b": 262144,
    "qwen3.6-35b-a3b": 262144,
}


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

    rows = {}
    for r in conn.execute(
        "SELECT model_id, tier, context_length FROM model_registry"
    ):
        rows[r["model_id"]] = r

    group_members = {
        r["model_id"]
        for r in conn.execute(
            "SELECT DISTINCT model_id FROM model_group_members WHERE is_active=1"
        )
    }

    to_update = []
    to_skip = []
    missing_row = []
    for model_id, value in CONTEXT_LENGTHS.items():
        row = rows.get(model_id)
        if row is None:
            missing_row.append(model_id)
            continue
        if row["context_length"]:
            to_skip.append((model_id, row["context_length"], value))
            continue
        to_update.append((model_id, value, row["tier"]))

    def prio(item):
        model_id, _, _ = item
        if model_id in group_members:
            return 0
        row = rows.get(model_id)
        if row and row["tier"] in ("T0", "T1", "T2"):
            return 1
        return 2

    print(f"\n=== 待补 context_length: {len(to_update)} 个 ===")
    for p in (0, 1, 2):
        items = sorted((x for x in to_update if prio(x) == p), key=lambda x: x[0])
        if not items:
            continue
        print(f"  -- P{p} ({len(items)}) --")
        for model_id, value, tier in items:
            tag = " [group]" if model_id in group_members else ""
            print(f"    {model_id:35s} {value:8d}  ({tier}){tag}")

    if to_skip:
        print(f"\n=== 已有值跳过 (不覆盖): {len(to_skip)} 个 ===")
        for model_id, old, new in to_skip:
            print(f"    {model_id}: 现有={old}, 候选={new}")
    if missing_row:
        print(f"\n=== registry 无行跳过: {len(missing_row)} 个 ===")
        print("    " + ", ".join(missing_row))

    if not to_update:
        print("\n[OK] 无需变更")
        conn.close()
        return

    if not args.apply:
        print("\n[DRY-RUN] 加 --apply 才执行")
        conn.close()
        return

    print("\n[APPLY] 开始回填...")
    try:
        conn.execute("BEGIN IMMEDIATE")
        for model_id, value, _ in to_update:
            conn.execute(
                "UPDATE model_registry SET context_length = ? "
                "WHERE model_id = ? AND (context_length IS NULL OR context_length = 0)",
                (value, model_id),
            )
            print(f"  [OK] {model_id} -> {value}")
        conn.commit()
        print(f"\n[OK] 回填完成: {len(to_update)} 个")
    except Exception as e:
        conn.rollback()
        print(f"[FAIL] 回滚: {e}")
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    main()
