"""V6.x migration: embeddings/rerank 魔搭 provider + 用量上限降级配置 (2026-12-27)

背景:
- SiliconFlow 免费 bge-m3 池 2026-12-27 长时间无响应 (4300+ 503 风暴);
  rag_demo 负责人决定切换 Qwen3-Embedding-4B, 并在魔搭自建
  Qwen/Qwen3-Embedding-4B-GGUF 作为免费兜底.
- 实测 SF 完整精度 vs 魔搭 GGUF 同批文本余弦 0.99952 / 检索 Top-1 12/12 一致,
  可做主备 (同模型不同部署).
- 费用: SF qwen3-embedding-4b / qwen3-reranker-4b 均 ¥0.14/M tokens; 配置
  每日 5M tokens 上限, 超限后自动切免费: embedding 切魔搭, rerank 跨模型降级
  到 BAAI/bge-reranker-v2-m3 (SF 免费).

改动 (幂等):
1. channels: INSERT modelscope_embedding (provider=modelscope_embed, priority=0,
   base_url=魔搭部署地址, billing_mode=free)
2. accounts: 无账号则复制既有 modelscope 账号的 api_key_ciphertext (同 token,
   不落明文)
3. model_registry.raw_ids: qwen3-embedding-4b 追加
   "modelscope_embed": "Qwen/Qwen3-Embedding-4B-GGUF"
4. price_snapshots: modelscope_embedding 渠道补 raw 名 0 元价行
   (Qwen/Qwen3-Embedding-4B-GGUF, source=manual)
5. settings_runtime['embeddings_usage_caps']: 写入两项日上限 5M tokens 配置:
   - qwen3-embedding-4b: capped_providers=[siliconflow], fallback_model=null
     (同模型落到 modelscope_embed)
   - qwen3-reranker-4b: capped_providers=[siliconflow],
     fallback_model=baai-bge-reranker-v2-m3

用法:
    python db/migrations/2026_12_27_v6x_embeddings_modelscope_caps.py            # dry-run
    python db/migrations/2026_12_27_v6x_embeddings_modelscope_caps.py --apply   # 实际执行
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

CHANNEL_NAME = "modelscope_embedding"
PROVIDER = "modelscope_embed"
BASE_URL = "https://ms-ens-f2b185eb-0861.api-inference.modelscope.cn/v1"
PRIORITY = 0  # 低于 siliconflow(1) = 主备中的备
RAW_MODEL = "Qwen/Qwen3-Embedding-4B-GGUF"
CANON_MODEL = "qwen3-embedding-4b"
RERANK_CANON = "qwen3-reranker-4b"
RERANK_FALLBACK = "baai-bge-reranker-v2-m3"
DAILY_LIMIT = 5_000_000
SETTINGS_KEY = "embeddings_usage_caps"
SOURCE_MODELSCOPE_ACCOUNT = "modelscope_01"


def get_db_path() -> str:
    import config
    db_path = config.settings.db_path
    if db_path == ":memory:":
        return "/tmp/test_aimc.db"
    return db_path


def _upsert_settings(conn: sqlite3.Connection, apply: bool):
    row = conn.execute(
        "SELECT value FROM settings_runtime WHERE key = ?", (SETTINGS_KEY,)
    ).fetchone()
    caps = {}
    if row and row["value"]:
        try:
            caps = json.loads(row["value"])
            if not isinstance(caps, dict):
                caps = {}
        except (json.JSONDecodeError, TypeError):
            print("  [WARN] 现有 embeddings_usage_caps 非 JSON, 将覆盖为新配置")
            caps = {}
    target = {
        CANON_MODEL: {
            "window": "daily_tokens",
            "limit": DAILY_LIMIT,
            "capped_providers": ["siliconflow"],
            "fallback_model": None,
        },
        RERANK_CANON: {
            "window": "daily_tokens",
            "limit": DAILY_LIMIT,
            "capped_providers": ["siliconflow"],
            "fallback_model": RERANK_FALLBACK,
        },
    }
    changed = False
    for model, cfg in target.items():
        if caps.get(model) != cfg:
            caps[model] = cfg
            changed = True
    if not changed:
        print("  [OK] embeddings_usage_caps 已含目标配置")
        return
    print(f"  [{'PATCH' if row else 'INSERT'}] embeddings_usage_caps = "
          f"{json.dumps(caps, ensure_ascii=False)}")
    if apply:
        conn.execute(
            "INSERT INTO settings_runtime (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (SETTINGS_KEY, json.dumps(caps, ensure_ascii=False), datetime.now().isoformat(sep=" ")),
        )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    apply = args.apply

    db_path = get_db_path()
    print(f"db path: {db_path}  mode: {'APPLY' if apply else 'DRY-RUN'}")

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    # --- 先校验依赖 ---
    canon_reg = conn.execute(
        "SELECT id, status, raw_ids FROM model_registry WHERE model_id = ?", (CANON_MODEL,)
    ).fetchone()
    if not canon_reg:
        print(f"[FAIL] model_registry 缺少 {CANON_MODEL}, 中止")
        conn.close()
        return
    for need in (RERANK_CANON, RERANK_FALLBACK):
        r = conn.execute(
            "SELECT id, status FROM model_registry WHERE model_id = ?", (need,)
        ).fetchone()
        if not r or r["status"] != "active":
            print(f"[FAIL] model_registry 缺少/未激活 {need}, 中止")
            conn.close()
            return
    src_acc = conn.execute(
        "SELECT a.id, a.api_key_ciphertext, a.encryption_version "
        "FROM accounts a JOIN channels c ON c.id = a.channel_id "
        "WHERE a.account_name = ? AND a.status = 'active'", (SOURCE_MODELSCOPE_ACCOUNT,)
    ).fetchone()
    if not src_acc or not src_acc["api_key_ciphertext"]:
        print(f"[FAIL] 源账号 {SOURCE_MODELSCOPE_ACCOUNT} 不存在或无密文 key, 中止")
        conn.close()
        return

    try:
        # --- 1. channel ---
        ch = conn.execute(
            "SELECT id, name, provider, base_url, priority FROM channels WHERE name = ?",
            (CHANNEL_NAME,),
        ).fetchone()
        if ch:
            channel_id = ch["id"]
            print(f"[OK] channel 已存在: id={channel_id} provider={ch['provider']} "
                  f"base_url={ch['base_url']} priority={ch['priority']}")
            if ch["base_url"] != BASE_URL or ch["provider"] != PROVIDER:
                print(f"  [PATCH] channel 更新 provider={PROVIDER} base_url={BASE_URL} priority={PRIORITY}")
                if apply:
                    conn.execute(
                        "UPDATE channels SET provider=?, base_url=?, priority=?, status='active' WHERE id=?",
                        (PROVIDER, BASE_URL, PRIORITY, channel_id),
                    )
        else:
            print(f"[INSERT] channel {CHANNEL_NAME} provider={PROVIDER} base_url={BASE_URL} priority={PRIORITY}")
            if apply:
                cur = conn.execute(
                    "INSERT INTO channels (name, provider, base_url, status, priority, "
                    "provider_type, billing_mode, created_at, updated_at, api_style, "
                    "supports_prompt_cache) VALUES (?, ?, ?, 'active', ?, 'third_party', "
                    "'free', ?, ?, 'openai', 0)",
                    (CHANNEL_NAME, PROVIDER, BASE_URL, PRIORITY,
                     datetime.now().isoformat(sep=" "), datetime.now().isoformat(sep=" ")),
                )
                channel_id = cur.lastrowid
            else:
                channel_id = None

        # --- 2. account (复用 modelscope_01 密文, 不落明文) ---
        acc = None
        if channel_id:
            acc = conn.execute(
                "SELECT id, account_name FROM accounts WHERE channel_id = ?", (channel_id,)
            ).fetchone()
        if acc:
            print(f"[OK] account 已存在: id={acc['id']} name={acc['account_name']} (channel={channel_id})")
        else:
            print(f"[INSERT] account modelscope_embed_01 (channel={channel_id}) "
                  f"复制 {SOURCE_MODELSCOPE_ACCOUNT} 密文 (len={len(src_acc['api_key_ciphertext'])})")
            if apply:
                conn.execute(
                    "INSERT INTO accounts (channel_id, account_name, api_key, "
                    "api_key_ciphertext, status, encryption_version, created_at, updated_at) "
                    "VALUES (?, 'modelscope_embed_01', '', ?, 'active', ?, ?, ?)",
                    (channel_id, bytes(src_acc["api_key_ciphertext"]),
                     src_acc["encryption_version"] or 1,
                     datetime.now().isoformat(sep=" "), datetime.now().isoformat(sep=" ")),
                )

        # --- 3. registry raw_ids ---
        raw_ids = json.loads(canon_reg["raw_ids"] or "{}")
        if raw_ids.get(PROVIDER) == RAW_MODEL:
            print(f"[OK] model_registry[{CANON_MODEL}].raw_ids 已含 {PROVIDER}={RAW_MODEL}")
        else:
            raw_ids[PROVIDER] = RAW_MODEL
            print(f"[PATCH] model_registry[{CANON_MODEL}].raw_ids -> "
                  f"{json.dumps(raw_ids, ensure_ascii=False)}")
            if apply:
                conn.execute(
                    "UPDATE model_registry SET raw_ids = ? WHERE model_id = ?",
                    (json.dumps(raw_ids, ensure_ascii=False), CANON_MODEL),
                )

        # --- 4. raw 名价行 ---
        price_channel_id = channel_id
        price_row = None
        if price_channel_id:
            price_row = conn.execute(
                "SELECT id FROM price_snapshots WHERE channel_id = ? AND model = ? "
                "AND price_type = 'normal' AND time_range = '全天'",
                (price_channel_id, RAW_MODEL),
            ).fetchone()
        if price_row:
            print(f"[OK] price_snapshots raw 行已存在 id={price_row['id']}")
        else:
            print(f"[INSERT] price_snapshots raw 行 {RAW_MODEL} (0/0, source=manual, channel={price_channel_id})")
            if apply:
                conn.execute(
                    "INSERT INTO price_snapshots (channel_id, model, price_type, time_range, "
                    "input_price, output_price, unit, source, created_at, raw_model_id, "
                    "cached_input_price, is_promotion, currency) "
                    "VALUES (?, ?, 'normal', '全天', 0.0, 0.0, '元/百万tokens', 'manual', ?, ?, "
                    "0.0, 0, 'CNY')",
                    (price_channel_id, RAW_MODEL, datetime.now().isoformat(sep=" "), RAW_MODEL),
                )

        # --- 5. 日 token 上限配置 ---
        _upsert_settings(conn, apply)

        if apply:
            conn.commit()
            print("\n[done] 已提交")
        else:
            print("\n[dry-run] 未写入; 加 --apply 执行")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
