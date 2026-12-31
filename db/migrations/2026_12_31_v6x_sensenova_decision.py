"""V6.x (2026-12-31): SenseNova Decision 接入 — 渠道/账号/注册表/价行

背景 (transcript-corpus/sensenova-decision-plan.md §2.1/§2.3):
- sensenova-decision 走独立协议 POST /sensenova-decision/v1/systemone
  (非 OpenAI chat), 复用现有 sensenova_official 的 tokenplan 账号/key。
- 上游路径与 sensenova_official 的 /v1 不同, 故新建渠道行 sensenova_decision
  (api_base=https://token.sensenova.cn/sensenova-decision/v1), 账号行复制
  同一批 key 密文 (Fernet 密文, 同 master key 可直接复用)。

本迁移 (全部幂等):
1. channels 新增 sensenova_decision (priority 同 sensenova_official,
   billing_mode=subscription / provider_type=official)
2. accounts 复制 sensenova_official 的 active 账号 (同名 + 同密文)
3. model_registry 新增 sensenova-decision (active / multimodal / 不进任何组)
4. price_snapshots 新增 sensenova_decision × sensenova-decision (0/0 tokenplan)

用法:
    python db/migrations/2026_12_31_v6x_sensenova_decision.py            # dry-run
    python db/migrations/2026_12_31_v6x_sensenova_decision.py --apply   # 实际迁移
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent.parent
sys.path.insert(0, str(ROOT))

SOURCE_CHANNEL = "sensenova_official"
TARGET_CHANNEL = "sensenova_decision"
TARGET_PROVIDER = "sensenova"
TARGET_BASE_URL = "https://token.sensenova.cn/sensenova-decision/v1"
TARGET_MODEL = "sensenova-decision"
TARGET_BILLING_MODE = "subscription"  # tokenplan
REGISTRY_CAPABILITIES = '["decision", "vision"]'
REGISTRY_NOTES = (
    "商汤日日新决策模型: POST /sensenova-decision/v1/systemone "
    "(choice/score/noul/box), 不进任何 tier:/scene: 组 (is_chat_model 排除); "
    "tokenplan 积分池; 2026-12-31 接入 (sensenova-decision-plan.md)"
)


def get_db_path() -> str:
    import config
    db_path = config.settings.db_path
    if db_path == ":memory:":
        return "/tmp/test_aimc.db"
    return db_path


def _channel_row(conn, name: str):
    return conn.execute(
        "SELECT * FROM channels WHERE name = ?", (name,)
    ).fetchone()


def run(conn: sqlite3.Connection, apply: bool = False) -> dict:
    """执行迁移 (幂等)。返回各步骤的计划/结果 dict (测试可直接调用)。"""
    conn.row_factory = sqlite3.Row
    plan = {
        "channel_added": False,
        "accounts_added": [],
        "registry_added": False,
        "price_added": False,
        "notes": [],
    }

    src = _channel_row(conn, SOURCE_CHANNEL)
    if src is None:
        raise RuntimeError(f"源渠道 {SOURCE_CHANNEL} 不存在, 无法继续")

    # ============ 1. 渠道行 ============
    tgt = _channel_row(conn, TARGET_CHANNEL)
    if tgt is None:
        print(f"  [TO-ADD] channel {TARGET_CHANNEL} "
              f"(provider={TARGET_PROVIDER}, api_base={TARGET_BASE_URL}, "
              f"priority={src['priority']}, billing_mode={TARGET_BILLING_MODE})")
        plan["channel_added"] = True
    else:
        print(f"  [EXISTS] channel {TARGET_CHANNEL} id={tgt['id']} "
              f"api_base={tgt['api_base']} base_url={tgt['base_url']} "
              f"priority={tgt['priority']} billing_mode={tgt['billing_mode']}")
        if (tgt["api_base"] or "").rstrip("/") != TARGET_BASE_URL.rstrip("/"):
            plan["notes"].append(
                f"WARN: {TARGET_CHANNEL} api_base={tgt['api_base']!r} "
                f"!= 预期 {TARGET_BASE_URL!r} (SENSENOVA_BASE_URL env 会覆盖 "
                "provider=sensenova 的 base_url, 必须显式 api_base)"
            )

    if apply and plan["channel_added"]:
        # api_base 必须显式设置: _resolve_effective_base_url 在 provider=sensenova
        # 且 api_base 为空时会被 SENSENOVA_BASE_URL env 覆盖 (生产 .env 已设),
        # 决策渠道路径是 /sensenova-decision/v1 不是 /v1, 不能被 env 覆盖
        conn.execute(
            "INSERT INTO channels (name, provider, base_url, status, priority, "
            "provider_type, billing_mode, api_base, api_style, "
            "supports_prompt_cache, disable_thinking_pass_through, "
            "disable_thinking_inject, requires_reasoning_echo, "
            "sanitize_tool_history, sanitize_message_reasoning, "
            "drop_params, auto_drop_params, created_at, updated_at) "
            "VALUES (?, ?, ?, 'active', ?, 'official', ?, ?, 'openai', "
            "0, 1, 0, 0, 0, 0, NULL, 1, "
            "datetime('now','localtime'), datetime('now','localtime'))",
            (TARGET_CHANNEL, TARGET_PROVIDER, TARGET_BASE_URL,
             src["priority"], TARGET_BILLING_MODE, TARGET_BASE_URL),
        )
        tgt = _channel_row(conn, TARGET_CHANNEL)
        print(f"  [OK] 新增渠道 {TARGET_CHANNEL} id={tgt['id']}")
    tgt_id = tgt["id"] if tgt is not None else None

    # ============ 2. 账号行 (复制 key 密文) ============
    src_accounts = conn.execute(
        "SELECT * FROM accounts WHERE channel_id = ? AND status = 'active' "
        "ORDER BY id",
        (src["id"],),
    ).fetchall()
    existing_names = set()
    if tgt_id is not None:
        existing_names = {
            r["account_name"]
            for r in conn.execute(
                "SELECT account_name FROM accounts WHERE channel_id = ?",
                (tgt_id,),
            ).fetchall()
        }
    to_add = [a for a in src_accounts if a["account_name"] not in existing_names]
    if not to_add:
        print(f"  [OK] 账号已齐 (source active={len(src_accounts)})")
    for a in to_add:
        print(f"  [TO-ADD] account {TARGET_CHANNEL}/{a['account_name']} "
              f"(ciphertext copy, status={a['status']})")
        plan["accounts_added"].append(a["account_name"])
    if apply and to_add and tgt_id is not None:
        for a in to_add:
            notes = a["notes"]
            marker = f"decision 渠道复用 {SOURCE_CHANNEL} key"
            if not notes:
                notes = marker
            elif marker not in notes:
                notes = f"{notes} · {marker}"
            conn.execute(
                "INSERT INTO accounts (channel_id, account_name, api_key, "
                "api_key_ciphertext, status, quota_total, quota_used, "
                "last_rotated_at, expires_at, notes, encryption_version, "
                "quota_plan, last_success_at, last_error_at, last_error_type, "
                "manual_disabled_at, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, "
                "NULL, datetime('now','localtime'), datetime('now','localtime'))",
                (tgt_id, a["account_name"], a["api_key"] or "",
                 a["api_key_ciphertext"], a["status"], a["quota_total"],
                 a["quota_used"], a["last_rotated_at"], a["expires_at"],
                 notes, a["encryption_version"], a["quota_plan"]),
            )
            print(f"  [OK] 新增账号 {TARGET_CHANNEL}/{a['account_name']}")

    # ============ 3. model_registry ============
    reg = conn.execute(
        "SELECT id, status, modality, tier FROM model_registry WHERE model_id = ?",
        (TARGET_MODEL,),
    ).fetchone()
    if reg is None:
        print(f"  [TO-ADD] model_registry {TARGET_MODEL} "
              f"(family=sensenova, tier=T2, modality=multimodal, status=active)")
        plan["registry_added"] = True
    else:
        print(f"  [EXISTS] model_registry {TARGET_MODEL} id={reg['id']} "
              f"status={reg['status']} modality={reg['modality']} tier={reg['tier']}")
    if apply and plan["registry_added"]:
        conn.execute(
            "INSERT INTO model_registry (model_id, family, display_name, tier, "
            "capabilities, context_length, modality, benchmark_scores, "
            "is_open_source, release_date, status, notes, created_at, updated_at, "
            "raw_ids, supports_prompt_cache, list_input_price, list_output_price) "
            "VALUES (?, 'sensenova', 'SenseNova Decision', 'T2', ?, NULL, "
            "'multimodal', NULL, 0, NULL, 'active', ?, "
            "datetime('now','localtime'), datetime('now','localtime'), "
            "NULL, 0, NULL, NULL)",
            (TARGET_MODEL, REGISTRY_CAPABILITIES, REGISTRY_NOTES),
        )
        print(f"  [OK] 新增 model_registry {TARGET_MODEL}")

    # ============ 4. price_snapshots (0/0 tokenplan) ============
    ps = None
    if tgt_id is not None:
        ps = conn.execute(
            "SELECT id, input_price, output_price FROM price_snapshots "
            "WHERE channel_id = ? AND model = ? AND price_type = 'normal' "
            "AND time_range = '全天'",
            (tgt_id, TARGET_MODEL),
        ).fetchone()
    if ps is None:
        print(f"  [TO-ADD] price_snapshots {TARGET_CHANNEL} × {TARGET_MODEL} "
              f"(0.0/0.0 tokenplan)")
        plan["price_added"] = True
    else:
        print(f"  [EXISTS] price_snapshots id={ps['id']} "
              f"{ps['input_price']}/{ps['output_price']}")
    if apply and plan["price_added"] and tgt_id is not None:
        conn.execute(
            "INSERT INTO price_snapshots (channel_id, model, price_type, "
            "time_range, input_price, output_price, unit, effective_from, "
            "effective_to, source, created_at, raw_model_id, "
            "cached_input_price, cache_write_price, currency, is_promotion) "
            "VALUES (?, ?, 'normal', '全天', 0.0, 0.0, '元/百万tokens', NULL, "
            "NULL, 'manual', datetime('now','localtime'), ?, NULL, NULL, "
            "'CNY', 0)",
            (tgt_id, TARGET_MODEL, TARGET_MODEL),
        )
        print(f"  [OK] 新增价行 {TARGET_CHANNEL} × {TARGET_MODEL}")

    # ============ 5. 组员护栏核对 (只读提示) ============
    gm = conn.execute(
        "SELECT group_id FROM model_group_members WHERE model_id = ? "
        "AND is_active = 1",
        (TARGET_MODEL,),
    ).fetchall()
    if gm:
        groups = ", ".join(r["group_id"] for r in gm)
        plan["notes"].append(f"WARN: {TARGET_MODEL} 仍在组内: {groups} (应移出)")
        print(f"  [WARN] {TARGET_MODEL} 仍在组内: {groups} — 请人工移出")
    else:
        print(f"  [OK] {TARGET_MODEL} 无活跃组成员 (不进任何组)")

    return plan


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    db_path = get_db_path()
    print(f"db path: {db_path}")
    conn = sqlite3.connect(db_path)
    try:
        print("\n=== SenseNova Decision 接入迁移 ===")
        if args.apply:
            conn.execute("BEGIN")
            try:
                plan = run(conn, apply=True)
                conn.execute("COMMIT")
                print("\n[OK] 迁移完成")
            except Exception as e:
                conn.execute("ROLLBACK")
                print(f"[FAIL] 迁移失败: {e}")
                raise
        else:
            plan = run(conn, apply=False)
            print("\n[DRY-RUN] 加 --apply 才执行")
        if plan.get("notes"):
            print("\n注意:")
            for n in plan["notes"]:
                print(f"  - {n}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
