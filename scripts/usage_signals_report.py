"""P3 第 1 步: 真实用量行为信号报告 — 验证能否用现有日志区分模型档位

背景 (2026-12-05, 用户拍板「真实用量 + 少量脚本化多步题 + 边界按需 agent 评测」):
- 单轮问答题库在顶端拉不开 (qwen3.5-4b 90 分 vs 旗舰并列) — 知识的快答题现代
  小模型已饱和; 长程/agent 行为维度 (业界 Terminal Bench / SWE-bench 测的)
  才是旗舰区分面。
- 本脚本先验证: usage_logs (永久) + request_transcripts (72h 保留) 能否稳定
  算出 4 个行为信号, 且信号真的把旗舰与小模型拉开。全只读, 不写库。

信号定义 (全部按 usage_logs.model 聚合):
1. 多轮深度    transcripts.request_body.messages 里 role=user 消息数 (对话轮数)
               的均值/中位数/最大 — agent 会话纵深证据
2. 工具失败率  请求含 assistant tool_calls (或 message_skeleton 的 'a~tc') 且
               status_code != 200 → 工具回合失败数 / 工具回合总数
3. 长上下文占比  usage_logs.input_tokens ≥ 32k / ≥ 128k 请求占比 + p95/max
4. 换道率       usage_logs.failed_channels NOT NULL (成功前换过道/failover) 占比
               + error_type 非空占比 (上游直错, 网关没兜住)

用法:
    /opt/aimc/.venv/bin/python scripts/usage_signals_report.py \
        [--db /opt/aimc/data/aimc.db] [--days 14] [--min-n 50]
只读 (SQLite URI mode=ro)。输出横表按请求量排序, 样本 < --min-n 的模型不参与
信号比较 (信号需足够样本才可信), 只单独列出。

依赖: 仅 Python 标准库 (sqlite3/json) — 不 import 项目模块, 避免环境耦合。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import statistics
import sys
from collections import defaultdict
from datetime import datetime, timedelta

LONG_CTX_LOW = 32000      # ≥32k input 视为"长上下文请求"
LONG_CTX_HIGH = 128000    # ≥128k input 视为"超长上下文请求"


def _fmt_pct(x: float) -> str:
    return f"{x * 100:.1f}%"


class ModelSignals:
    """单模型聚合信号 (usage 与 transcripts 分开记)."""

    def __init__(self, model: str):
        self.model = model
        # usage_logs
        self.req = 0
        self.ok = 0
        self.err = 0
        self.failover = 0          # failed_channels 非空 (成功前换过道)
        self.inputs: list[int] = []
        # transcripts
        self.tr = 0
        self.tr_parse_fail = 0
        self.user_turns: list[int] = []
        self.tool_rounds = 0
        self.tool_fail = 0


def _emit_text_row(cols: list, widths: list[int]) -> str:
    cells = []
    for c, w in zip(cols, widths):
        s = str(c)
        cells.append(s[:w].ljust(w))
    return "  ".join(cells).rstrip()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default="/opt/aimc/data/aimc.db")
    ap.add_argument("--days", type=int, default=14, help="usage_logs 窗口 (天)")
    ap.add_argument("--min-n", type=int, default=50, help="信号比较的最低请求样本")
    args = ap.parse_args()

    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    cutoff = (datetime.now() - timedelta(days=args.days)).strftime("%Y-%m-%d %H:%M:%S")

    sig: dict[str, ModelSignals] = defaultdict(lambda: None)

    def get(model: str) -> ModelSignals:
        s = sig[model]
        if s is None:
            s = sig[model] = ModelSignals(model)
        return s

    # ---------------- 1. usage_logs (永久): 长上下文 / 错误率 / 换道率 ----------------
    cur = conn.execute(
        "SELECT model, status_code, error_type, failed_channels, input_tokens "
        "FROM usage_logs WHERE created_at >= ? AND model IS NOT NULL", (cutoff,))
    for row in cur:
        s = get(row["model"])
        s.req += 1
        code = row["status_code"]
        if code is not None and code < 400:
            s.ok += 1
        if row["error_type"]:
            s.err += 1
        if row["failed_channels"] is not None and row["failed_channels"] != "null":
            s.failover += 1
        if row["input_tokens"] is not None:
            s.inputs.append(row["input_tokens"])

    # ---------------- 2. request_transcripts (72h 保留): 多轮深度 / 工具失败率 ----------------
    cur = conn.execute(
        "SELECT model, request_body, message_skeleton, status_code "
        "FROM request_transcripts WHERE model IS NOT NULL")
    for row in cur:
        s = get(row["model"])
        s.tr += 1
        turns = None
        has_tool = "a~tc" in (row["message_skeleton"] or "")
        body = row["request_body"] or ""
        if body:
            try:
                msgs = json.loads(body).get("messages") or []
                turns = sum(1 for m in msgs if isinstance(m, dict) and m.get("role") == "user")
                if not has_tool:
                    has_tool = any(
                        isinstance(m, dict) and m.get("role") == "assistant"
                        and m.get("tool_calls") for m in msgs)
            except json.JSONDecodeError:
                s.tr_parse_fail += 1
        if turns is not None:
            s.user_turns.append(turns)
        if has_tool:
            s.tool_rounds += 1
            if row["status_code"] is not None and row["status_code"] >= 400:
                s.tool_fail += 1

    conn.close()

    # ---------------- 输出 ----------------
    ordered = [s for s in sig.values() if s.req > 0]
    ordered.sort(key=lambda s: -s.req)
    enough = [s for s in ordered if s.req >= args.min_n]
    sparse = [s for s in ordered if s.req < args.min_n]

    print(f"=== 用量信号报告 (window={args.days}d, 截止 {datetime.now():%Y-%m-%d %H:%M}, "
          f"min-n={args.min_n}) ===")
    print(f"usage_logs 样本: {sum(s.req for s in ordered)} 条 / {len(ordered)} 模型; "
          f"transcripts 样本: {sum(s.tr for s in ordered)} 条 (解析失败 "
          f"{sum(s.tr_parse_fail for s in ordered)})")

    if not enough:
        print(f"\n[!] 无模型达到 min-n={args.min_n} 样本, 信号不可比 (只看总量):")
        for s in ordered[:15]:
            print(f"    {s.model}: req={s.req} tr={s.tr}")
        return 0

    hdr = ["model", "req", "ok%", "err%", "换道%", "长ctx≥32k%", "≥128k%",
           "in_p95_k", "in_max_k", "tr", "轮数中位", "轮数均值", "轮数max",
           "工具%", "工具失败%"]
    widths = [26, 6, 7, 7, 7, 10, 8, 9, 9, 6, 9, 9, 8, 7, 9]
    print("\n" + _emit_text_row(hdr, widths))
    print("-" * 140)
    for s in enough:
        n_in = len(s.inputs)
        long_low = sum(1 for t in s.inputs if t >= LONG_CTX_LOW) / n_in if n_in else 0.0
        long_high = sum(1 for t in s.inputs if t >= LONG_CTX_HIGH) / n_in if n_in else 0.0
        p95_in = sorted(s.inputs)[min(n_in - 1, int(n_in * 0.95))] if n_in else 0
        max_in = max(s.inputs) if n_in else 0
        depth_med = statistics.median(s.user_turns) if s.user_turns else 0
        depth_avg = statistics.mean(s.user_turns) if s.user_turns else 0.0
        depth_max = max(s.user_turns) if s.user_turns else 0
        tool_share = s.tool_rounds / s.tr if s.tr else 0.0
        tool_fail = s.tool_fail / s.tool_rounds if s.tool_rounds else 0.0
        row = [
            s.model, s.req, _fmt_pct(s.ok / s.req), _fmt_pct(s.err / s.req),
            _fmt_pct(s.failover / s.req), _fmt_pct(long_low), _fmt_pct(long_high),
            f"{p95_in / 1000:.1f}", f"{max_in / 1000:.1f}",
            s.tr, depth_med, f"{depth_avg:.1f}", depth_max,
            _fmt_pct(tool_share), _fmt_pct(tool_fail),
        ]
        print(_emit_text_row(row, widths))

    if sparse:
        print(f"\n样本不足 ({args.min_n}) 未参与信号比较: " +
              ", ".join(f"{s.model}(req={s.req},tr={s.tr})" for s in sparse[:20]))

    # ---------------- 3. 可读结论 ----------------
    print("\n=== 信号是否拉开模型 (定性) ===")
    if len(enough) >= 2:
        top = sorted(enough, key=lambda s: -(s.ok / s.req))[:3]
        print(f"成功率 Top3: {', '.join(s.model for s in top)}")
        long_rank = sorted(enough, key=lambda s: -(
            sum(1 for t in s.inputs if t >= LONG_CTX_LOW) / len(s.inputs) if s.inputs else 0))[:3]
        print(f"长上下文占比 Top3: {', '.join(s.model for s in long_rank)}")
        depth_rank = sorted(enough, key=lambda s: -(statistics.median(s.user_turns) if s.user_turns else 0))[:3]
        print(f"多轮深度中位 Top3: {', '.join(s.model for s in depth_rank)}")
        tfr = [(s.model, s.tool_fail / s.tool_rounds if s.tool_rounds else 0.0)
               for s in enough if s.tool_rounds >= 10]
        if tfr:
            tfr.sort(key=lambda x: x[1])
            print(f"工具回合成功率 Top3 (工具回合≥10): "
                  f"{', '.join(f'{m}({_fmt_pct(1 - f)})' for m, f in tfr[:3])}")
        else:
            print("工具回合样本不足 (≥10 的模型无), 该信号暂不可用")
    return 0


if __name__ == "__main__":
    sys.exit(main())