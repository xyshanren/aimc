"""V6.x rollback: 撤销魔搭 embedding 分流 + SF 用量上限配置 (2026-12-29)

背景:
- 2026-12-27 为 rag_demo 切换 Qwen3-Embedding-4B 并引入:
  - 渠道 modelscope_embedding (provider=modelscope_embed, priority=0)
  - 账号 modelscope_embed_01 (复用 modelscope_01 密文)
  - model_registry[qwen3-embedding-4b].raw_ids 追加 modelscope_embed
  - price_snapshots raw 0 元行 Qwen/Qwen3-Embedding-4B-GGUF
  - settings_runtime['embeddings_usage_caps'] 日 5M 上限 + rerank fallback
- 试用几天发现魔搭侧 qwen3-embedding-4b 服务不稳定 (常见 425 waking up /
  积分耗尽), 2026-12-29 用户拍板: 撤销魔搭侧分流, 并撤销硅基流动侧限流。
- 网关多 provider 路由/上限能力代码保留 (当前无配置即休眠), 仅清理生产配置。

改动 (幂等):
1. price_snapshots: 删除 modelscope_embedding 渠道的
   Qwen/Qwen3-Embedding-4B-GGUF 0 元 raw 行
2. accounts: 删除 modelscope_embedding 渠道下的账号
3. channels: 删除 modelscope_embedding 渠道 (provider=modelscope_embed)
4. model_registry[qwen3-embedding-4b].raw_ids: 移除 modelscope_embed 键
5. settings_runtime: 删除 embeddings_usage_caps (撤销 5M/天上限与 rerank 降级)

用法:
    python db/migrations/2026_12_29_v6x_rollback_modelscope_embedding_caps.py            # dry-run
    python db/migrations/2026_12_29_v6x_rollback_modelscope_embedding_caps.py --apply   # 实际执行
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent.parent
sys.path.insert(0, str(ROOT))

CHANNEL_NAME = "modelscope_embedding"
PROVIDER = "modelscope_embed"
RAW_MODEL = "Qwen/Qwen3-Embedding-4B-GGUF"
CANON_MODEL = "qwen3-embedding-4b"
SETTINGS_KEY = "embeddings_usage_caps"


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
    apply = args.apply

    db_path = get_db_path()
    print(f"db path: {db_path}  mode: {'APPLY' if apply else 'DRY-RUN'}")

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    try:
        ch = conn.execute(
            "SELECT id, name, provider FROM channels WHERE name = ? AND provider = ?",
            (CHANNEL_NAME, PROVIDER),
        ).fetchone()
        channel_id = ch["id"] if ch else None
        print(f"channel: {'id=%d' % channel_id if ch else '不存在 (已清理)'}")

        # 1. price row
        if channel_id:
            pc = conn.execute(
                "SELECT COUNT(*) FROM price_snapshots WHERE channel_id = ? AND model = ?",
                (channel_id, RAW_MODEL),
            ).fetchone()[0]
            print(f"[{'DELETE' if pc else 'OK'}] price_snapshots raw 行 count={pc}")
            if apply and pc:
                conn.execute(
                    "DELETE FROM price_snapshots WHERE channel_id = ? AND model = ?",
                    (channel_id, RAW_MODEL),
                )
            # 2. accounts
            ac = conn.execute(
                "SELECT COUNT(*) FROM accounts WHERE channel_id = ?", (channel_id,)
            ).fetchone()[0]
            print(f"[{'DELETE' if ac else 'OK'}] accounts under channel count={ac}")
            if apply and ac:
                conn.execute("DELETE FROM accounts WHERE channel_id = ?", (channel_id,))
            # 3. channel
            print(f"[DELETE] channel {CHANNEL_NAME} id={channel_id}")
            if apply:
                conn.execute(
                    "DELETE FROM channels WHERE id = ? AND name = ? AND provider = ?",
                    (channel_id, CHANNEL_NAME, PROVIDER),
                )
        else:
            print("[OK] price/accounts/channel 无需清理")

        # 4. registry raw_ids
        reg = conn.execute(
            "SELECT id, raw_ids FROM model_registry WHERE model_id = ?", (CANON_MODEL,)
        ).fetchone()
        if not reg:
            print(f"[FAIL] model_registry 缺少 {CANON_MODEL}")
        else:
            raw_ids = json.loads(reg["raw_ids"] or "{}")
            if PROVIDER in raw_ids:
                raw_ids.pop(PROVIDER, None)
                print(f"[PATCH] model_registry[{CANON_MODEL}].raw_ids -> "
                      f"{json.dumps(raw_ids, ensure_ascii=False)}")
                if apply:
                    conn.execute(
                        "UPDATE model_registry SET raw_ids = ? WHERE model_id = ?",
                        (json.dumps(raw_ids, ensure_ascii=False), CANON_MODEL),
                    )
            else:
                print(f"[OK] raw_ids 无 {PROVIDER} 键: {json.dumps(raw_ids, ensure_ascii=False)}")
            if not raw_ids.get("siliconflow"):
                print("[WARN] raw_ids 缺 siliconflow 键, 请人工检查")

        # 5. settings caps
        row = conn.execute(
            "SELECT value FROM settings_runtime WHERE key = ?", (SETTINGS_KEY,)
        ).fetchone()
        if row:
            print(f"[DELETE] settings_runtime[{SETTINGS_KEY}] = {(row['value'] or '')[:120]}")
            if apply:
                conn.execute("DELETE FROM settings_runtime WHERE key = ?", (SETTINGS_KEY,))
        else:
            print(f"[OK] settings_runtime 无 {SETTINGS_KEY}")

        if apply:
            conn.commit()
            print("\n[done] 已提交")
        else:
            print("\n[dry-run] 未写入; 加 --apply 执行")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
