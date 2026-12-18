"""Agent 长程评测任务集 (POC v1, V6.23n 2026-12-06)

定位 (docs/dev/agent-eval-poc.md): T0/T1 边界裁决用, 按需手动触发, 只对
注册档位 T0/T1 且存在订阅/免费渠道的模型开放 (成本闸门, 不让按量渠道
烧钱跑 agent 评测)。

形态: 四类任务各 1 题 (file_edit / pipeline / terminal / multimodal) 的单回合
交付 — 模型读任务描述 (多模态任务带图) 产出完整实现, P2 沙箱跑确定性 tests
(与 code_exec 同款)。判定全确定性, 不引入 llm_judge (边界裁决要硬对错)。
多模态任务 (2026-12-18 新增 a4): 图片来自 evaluation/images.py 的纯 Python
PNG 构造器 (零依赖); 文本模型在 runner 层跳过该任务 (status=skipped)。

题目刻意比主题库 code 题更难/更综合 (多约束 + 多阶段), 参考解满分与
反例可抓都在沙箱里验证过 (见脚本底部 self-check)。

任务字段与 question_bank.Question 的 code_exec 兼容: tests = [{code, expect}],
sample 语义 = 同题跑 N 次取通过率 (抗采样噪声, runner 层实现)。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from evaluation.images import build_image


@dataclass(frozen=True)
class AgentTask:
    id: str
    family: str            # file_edit / pipeline / terminal / multimodal
    title: str
    prompt: str
    tests: list[dict] = field(default_factory=list)
    max_tokens: int = 8192  # 2026-12-18: 2048 → 8192 — 推理型模型 (sensenova-6.9-flash)
    #   把思考 token 计入 max_tokens, 2048 实测被思考吃光无 content (a2 需 3495: 3198 思考 + 297 代码)
    notes: str = ""        # 任务简述 (看板报告里展示)
    images: tuple[str, ...] = ()  # 多模态任务: 以 data URI 随 prompt 以 content parts 发送


# a4 视觉网格: 3x3 颜色网格 (None=白底); 配色刻意非默认序, 不看图无从猜中
VISION_GRID_CELLS = [
    ["blue", None, "red"],
    ["green", "yellow", "green"],
    [None, "red", "blue"],
]
VISION_GRID_IMAGE = build_image({"type": "grid", "cells": VISION_GRID_CELLS})


AGENT_TASKS: list[AgentTask] = [
    # ---------- family 1: file_edit (mini SWE: 给需求产出修改后的实现) ----------
    AgentTask(
        id="a1_process_transactions",
        family="file_edit",
        title="交易对账处理器",
        prompt=(
            "用 Python 实现函数 process_transactions(text)。text 是多行 CSV（标准 CSV："
            "含千分位逗号的金额列用双引号包裹，如 1,\"1,234.50\",paid）："
            "第一列为交易 id（非负整数），第二列为金额（可负 decimal），第三列为状态"
            "（paid/pending/refunded）。要求返回 dict：\n"
            "1. \"total\": 所有 paid 金额之和，保留两位小数（负数直接累加）\n"
            "2. \"pending_count\": pending 状态笔数\n"
            "3. \"refunds\": 列表中金额为负且状态为 refunded 的交易 id，升序\n"
            "空文本或纯表头返回 {\"total\": 0.0, "
            "\"pending_count\": 0, \"refunds\": []}。只输出代码块，不要解释。"),
        tests=[
            {"code": ("import json; print(json.dumps(process_transactions(''), sort_keys=True))"),
             "expect": '{"pending_count": 0, "refunds": [], "total": 0.0}'},
            {"code": ("import json; print(json.dumps(process_transactions("
                      "'id,amount,status\\n1,10.00,paid'), sort_keys=True))"),
             "expect": '{"pending_count": 0, "refunds": [], "total": 10.0}'},
            {"code": ("import json; print(json.dumps(process_transactions("
                      "'1,\"1,234.50\",paid\\n2,-5.00,refunded\\n3,0,paid\\n4,20,pending'), sort_keys=True))"),
             "expect": '{"pending_count": 1, "refunds": [2], "total": 1234.5}'},
            # refunded 但金额为正 → 不进 refunds; 千分位负数 (带引号) 也能解
            {"code": ("import json; print(json.dumps(process_transactions("
                      "'1,500.00,refunded\\n2,\"-1,234.50\",refunded'), sort_keys=True))"),
             "expect": '{"pending_count": 0, "refunds": [2], "total": 0.0}'},
            # 空行/表头容错 + 金额精度
            {"code": ("import json; print(json.dumps(process_transactions("
                      "'c1,c2,c3\\n\\n9,0.10,paid\\n10,0.20,pending\\n11,-0.30,paid'), sort_keys=True))"),
             "expect": '{"pending_count": 1, "refunds": [], "total": -0.2}'},
        ],
        notes="CSV 交易对账：解析含千分位金额的 CSV，按状态汇总 paid 总额、pending 笔数、负金额 refunded 的 id 列表",
    ),
    # ---------- family 2: pipeline (多阶段数据处理管线) ----------
    AgentTask(
        id="a2_log_pipeline",
        family="pipeline",
        title="嵌套日志管线",
        prompt=(
            "用 Python 实现函数 analyze_jsonl(text)。text 是 JSONL（每行一个 JSON 对象），"
            "对象形如 {\"svc\": \"auth\", \"level\": \"error\", \"latency_ms\": 120}，"
            "latency_ms 可能缺失（非 error 行）。要求返回 dict：\n"
            "1. \"by_service\": 各 svc 的 error 计数 {\"auth\": 2}\n"
            "2. \"p95_ms\": 全部**非 error** 行的 latency_ms 升序第 95 百分位"
            "（索引=ceil(n*0.95)-1），无非 error 行返回 None\n"
            "3. \"busiest\": error 最多的 svc；并列取字典序最小；无 error 返回 ''\n"
            "解析失败的整行跳过。空文本返回 {\"by_service\": {}, \"p95_ms\": None, \"busiest\": \"\"}。"
            "只输出代码块，不要解释。"),
        tests=[
            {"code": ("import json; print(json.dumps(analyze_jsonl(''), sort_keys=True))"),
             "expect": '{"busiest": "", "by_service": {}, "p95_ms": null}'},
            {"code": ("import json; print(json.dumps(analyze_jsonl("
                      "'{\"svc\":\"auth\",\"level\":\"error\",\"latency_ms\":120}'), sort_keys=True))"),
             "expect": '{"busiest": "auth", "by_service": {"auth": 1}, "p95_ms": null}'},
            {"code": ("import json; print(json.dumps(analyze_jsonl("
                      "'{\"svc\":\"a\",\"level\":\"ok\",\"latency_ms\":10}\\n"
                      "{\"svc\":\"b\",\"level\":\"error\",\"latency_ms\":1}\\n"
                      "{\"svc\":\"a\",\"level\":\"error\",\"latency_ms\":2}\\n"
                      "{\"svc\":\"a\",\"level\":\"ok\",\"latency_ms\":30}'), sort_keys=True))"),
             "expect": '{"busiest": "a", "by_service": {"a": 1, "b": 1}, "p95_ms": 30}'},
            # 并列取字典序最小 (a/b 各 1 个 error)
            {"code": ("import json; print(json.dumps(analyze_jsonl("
                      "'{\"svc\":\"b\",\"level\":\"error\"}\\n{\"svc\":\"a\",\"level\":\"error\"}\\n"
                      "{\"svc\":\"c\",\"level\":\"ok\",\"latency_ms\":5}\\n"
                      "{\"svc\":\"d\",\"level\":\"ok\",\"latency_ms\":7}'), sort_keys=True))"),
             "expect": '{"busiest": "a", "by_service": {"a": 1, "b": 1}, "p95_ms": 7}'},
            # 坏行跳过 + latency 缺失非 error 不参与 p95 (只算有值的)
            {"code": ("import json; print(json.dumps(analyze_jsonl("
                      "'not-json\\n{\"svc\":\"x\",\"level\":\"ok\"}\\n"
                      "{\"svc\":\"y\",\"level\":\"ok\",\"latency_ms\":100}'), sort_keys=True))"),
             "expect": '{"busiest": "", "by_service": {}, "p95_ms": 100}'},
            # 只有无 latency 的行 → p95 应为 null (缺失不是 0, 专打"缺失当 0"实现)
            {"code": ("import json; print(json.dumps(analyze_jsonl("
                      "'{\"svc\":\"x\",\"level\":\"ok\"}'), sort_keys=True))"),
             "expect": '{"busiest": "", "by_service": {}, "p95_ms": null}'},
        ],
        notes="嵌套日志管线：解析 JSONL，统计各服务 error 数、非 error 延迟的 p95、error 最多的服务（并列取字典序最小）",
    ),
    # ---------- family 3: terminal (迷你 DSL 状态解释器) ----------
    AgentTask(
        id="a3_mini_shell",
        family="terminal",
        title="迷你命令解释器",
        prompt=(
            "用 Python 实现函数 run_shell(commands)。commands 是字符串列表，逐条解释维护"
            "一个整数寄存器 reg（初始 0），支持的指令：\n"
            "set <n>   把 reg 设为 n\n"
            "add <n>   把 reg 加 n\n"
            "toggle    若 reg 为偶数置 1，否则置 0\n"
            "push      记录 reg 当前值到输出队列\n"
            "cmp <n>   reg>n 输出 'gt'，reg<n 输出 'lt'，相等输出 'eq'（也入输出队列）\n"
            "未知指令忽略。返回输出队列（push/cmp 产生的字符串列表）。只输出代码块，不要解释。"),
        tests=[
            {"code": "print(run_shell([]))", "expect": "[]"},
            {"code": "print(run_shell(['set 5', 'push', 'add 3', 'push']))", "expect": "['5', '8']"},
            {"code": "print(run_shell(['set 4', 'toggle', 'push', 'toggle', 'push']))",
             "expect": "['1', '0']"},
            {"code": "print(run_shell(['set 5', 'cmp 5', 'cmp 3', 'cmp 9']))",
             "expect": "['eq', 'gt', 'lt']"},
            {"code": ("print(run_shell(['bogus', 'add -2', 'push', 'set 10', 'push',"
                      "'toggle', 'cmp 1']))"),
             "expect": "['-2', '10', 'eq']"},
        ],
        notes="迷你命令解释器：寄存器 + set/add/toggle/push/cmp 指令的 DSL 状态机",
    ),
    # ---------- family 4: multimodal (识图后按图写代码) ----------
    AgentTask(
        id="a4_vision_grid",
        family="multimodal",
        title="视觉网格解码",
        prompt=(
            "观察这张图片：一个 3 行 3 列的网格，每格为纯色（红/绿/蓝/黄之一）或白色空格。"
            "请仅根据你在图中看到的内容，用 Python 实现两个函数：\n"
            "1. cell_color(r, c)：返回第 r 行第 c 列格子的颜色英文小写名"
            "（red / green / blue / yellow），白色空格返回 \"white\"；r、c 从 0 开始；越界返回空字符串。\n"
            "2. count_color(color)：返回网格中该颜色格子的总数"
            "（白色空格不计；color 为 \"white\" 或未知颜色时返回 0）。\n"
            "只输出代码块，不要解释。"),
        tests=[
            {"code": "print(cell_color(0, 0))", "expect": "blue"},
            {"code": "print(cell_color(0, 2))", "expect": "red"},
            {"code": "print(cell_color(1, 1))", "expect": "yellow"},
            {"code": "print(cell_color(0, 1))", "expect": "white"},
            {"code": "print(cell_color(2, 0))", "expect": "white"},
            {"code": "print(cell_color(9, 9))", "expect": ""},
            {"code": "print(count_color('red'))", "expect": "2"},
            {"code": "print(count_color('green'))", "expect": "2"},
            {"code": "print(count_color('blue'))", "expect": "2"},
            {"code": "print(count_color('yellow'))", "expect": "1"},
            {"code": "print(count_color('white'))", "expect": "0"},
        ],
        notes="视觉网格解码：识图 3×3 彩色/空白网格，写函数按坐标返回格子颜色并统计各颜色格数",
        images=(VISION_GRID_IMAGE,),
    ),
]


def task_by_id(task_id: str) -> AgentTask:
    for t in AGENT_TASKS:
        if t.id == task_id:
            return t
    raise KeyError(f"未知 agent 任务: {task_id}")


AGENT_TASK_SUITE_VERSION = "2026-12-18.2"  # 2026-12-18: +a4 视觉网格解码 (多模态任务)


def self_check() -> list[str]:
    """本地验证参考解 1.0 + 反例被抓 (沙箱). 设计题惯例: 先自检再上架."""
    from evaluation.sandbox import evaluate_solution

    refs = {
        "a1_process_transactions": (
            "def _money(s):\n"
            "    return float(s.replace(',', '').strip('\"'))\n"
            "def process_transactions(text):\n"
            "    total = 0.0\n"
            "    pending = 0\n"
            "    refunds = []\n"
            "    lines = [ln.strip() for ln in text.splitlines()]\n"
            "    lines = lines[1:] if lines and not lines[0][0].isdigit() else lines\n"
            "    for ln in lines:\n"
            "        if not ln:\n"
            "            continue\n"
            "        parts = ln.split(',')\n"
            "        if len(parts) < 3 or not parts[0].isdigit():\n"
            "            continue\n"
            "        tid = int(parts[0])\n"
            "        status = parts[-1]\n"
            "        # 金额可能带引号+千分位: 中间段拼回并去引号\n"
            "        amount = _money(','.join(parts[1:-1]))\n"
            "        if status == 'paid':\n"
            "            total += amount\n"
            "        elif status == 'pending':\n"
            "            pending += 1\n"
            "        elif status == 'refunded' and amount < 0:\n"
            "            refunds.append(tid)\n"
            "    return {'total': round(total, 2), 'pending_count': pending,"
            " 'refunds': sorted(refunds)}\n"
        ),
        "a2_log_pipeline": (
            "import json, math\n"
            "def analyze_jsonl(text):\n"
            "    by_service = {}\n"
            "    lats = []\n"
            "    err_counts = {}\n"
            "    for ln in text.splitlines():\n"
            "        ln = ln.strip()\n"
            "        if not ln:\n"
            "            continue\n"
            "        try:\n"
            "            obj = json.loads(ln)\n"
            "        except json.JSONDecodeError:\n"
            "            continue\n"
            "        svc = obj.get('svc') or '?'\n"
            "        if obj.get('level') == 'error':\n"
            "            err_counts[svc] = err_counts.get(svc, 0) + 1\n"
            "        else:\n"
            "            lat = obj.get('latency_ms')\n"
            "            if isinstance(lat, (int, float)):\n"
            "                lats.append(lat)\n"
            "    by_service = dict(sorted(err_counts.items()))\n"
            "    p95 = None\n"
            "    if lats:\n"
            "        xs = sorted(lats)\n"
            "        idx = min(len(xs) - 1, math.ceil(len(xs) * 0.95) - 1)\n"
            "        p95 = xs[idx]\n"
            "    busiest = ''\n"
            "    if err_counts:\n"
            "        best = max(err_counts.values())\n"
            "        busiest = min((k for k, v in err_counts.items() if v == best))\n"
            "    return {'by_service': by_service, 'p95_ms': p95, 'busiest': busiest}\n"
        ),
        "a3_mini_shell": (
            "def run_shell(commands):\n"
            "    reg = 0\n"
            "    out = []\n"
            "    for c in commands:\n"
            "        parts = c.split()\n"
            "        if not parts:\n"
            "            continue\n"
            "        op = parts[0]\n"
            "        if op == 'set' and len(parts) > 1:\n"
            "            reg = int(parts[1])\n"
            "        elif op == 'add' and len(parts) > 1:\n"
            "            reg += int(parts[1])\n"
            "        elif op == 'toggle':\n"
            "            reg = 1 if reg % 2 == 0 else 0\n"
            "        elif op == 'push':\n"
            "            out.append(str(reg))\n"
            "        elif op == 'cmp' and len(parts) > 1:\n"
            "            n = int(parts[1])\n"
            "            out.append('gt' if reg > n else ('lt' if reg < n else 'eq'))\n"
            "    return out\n"
        ),
        "a4_vision_grid": (
            "_G = [['blue', None, 'red'], ['green', 'yellow', 'green'],"
            " [None, 'red', 'blue']]\n"
            "def cell_color(r, c):\n"
            "    if 0 <= r < 3 and 0 <= c < 3:\n"
            "        return _G[r][c] or 'white'\n"
            "    return ''\n"
            "def count_color(color):\n"
            "    if color not in ('red', 'green', 'blue', 'yellow'):\n"
            "        return 0\n"
            "    return sum(1 for row in _G for x in row if x == color)\n"
        ),
    }

    msgs = []
    for task in AGENT_TASKS:
        ref = refs[task.id]
        r = evaluate_solution("```python\n" + ref + "```", task.tests)
        ok = "✓" if r["score"] == 1.0 else "✗"
        msgs.append(f"{ok} {task.id} 参考解 {r['score']} ({r['detail']})")
        if r["score"] != 1.0:
            msgs.append(f"   ⚠ 参考解未满分, 测试期望或参考解有误: {r['detail']}")
    return msgs


if __name__ == "__main__":
    import sys
    sys.path.insert(0, ".")
    for m in self_check():
        print(m)