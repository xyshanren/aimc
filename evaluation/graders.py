"""单题评分器 — 脚本优先, LLM 裁判兜底

原则 (P1 轻量定位):
- 凡是能用脚本判定的一律脚本判 (exact/regex/json/constraints/code_static),
  保证可重复、零额外成本;
- 只有开放题 (逻辑理由/代码正确性) 才走 llm_judge — 裁判模型本身也是被测池一员,
  存在同源偏差, 但 P1 只求"定级粗筛", 偏差在可接受范围; P3 用 usage 数据回流修正。
- **绝不执行模型生成的代码** (code_static 只做 ast.parse 静态检查, 与 Mimosa
  安全基线一致) — 需要真跑测试的交给 P2 沙箱化设计, 不在 P1。

接口:
    grade_question(question, output, judge_fn=None) -> GradeResult(score, detail)

judge_fn 契约 (由 runner 提供):
    async def judge_fn(question, answer, rubric) -> tuple[float, str]
    answer 已截断到 max_chars*3 防裁判幻觉 (见 _TRUNCATE)。
"""

from __future__ import annotations

import ast
import inspect
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from evaluation.question_bank import Question


@dataclass
class GradeResult:
    score: float          # 0..1, 题目级合成分
    detail: str           # 人类可读的判定说明
    sub_results: list["GradeResult"] = field(default_factory=list)
    # V6.23e: 子项不可用 (裁判故障) — 不计入加权, 其余子项重新归一化
    unavailable: bool = False


def _norm(s: str) -> str:
    """exact 比较用归一化: 去空白 + 小写 + 去掉首尾标点/引号."""
    out = re.sub(r"\s+", "", s).strip().lower()
    return out.strip(" \t。.!！？?\"'“”‘’；;，,、()[]{}")


def _score_from_checks(passed: int, total: int) -> float:
    return 0.0 if total == 0 else passed / total


def _grade_exact(spec: dict, output: str, judge_fn: Optional[Callable] = None, question: Optional[Question] = None) -> GradeResult:
    ok = _norm(output) == _norm(str(spec["expected"]))
    return GradeResult(1.0 if ok else 0.0,
                       f"exact: {spec['expected']!r} 匹配成功" if ok
                       else f"exact: 期待 {spec['expected']!r}, 实际 {output[:80]!r}")


def _grade_regex(spec: dict, output: str, judge_fn: Optional[Callable] = None, question: Optional[Question] = None) -> GradeResult:
    flags = re.IGNORECASE if spec.get("ignore_case") else 0
    ok = re.search(spec["pattern"], output, flags) is not None
    return GradeResult(1.0 if ok else 0.0,
                       f"regex: {spec['pattern']!r} 命中" if ok
                       else f"regex: {spec['pattern']!r} 未命中 (输出前 120 字: {output[:120]!r})")


def _extract_json(text: str) -> Optional[dict]:
    """从输出里抠出第一个完整 JSON 对象 (容忍前后包话)."""
    start = text.find("{")
    if start < 0:
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(text[start:])
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None


def _values_equal(actual: Any, expected: Any) -> bool:
    if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
        return float(actual) == float(expected)
    return str(actual) == str(expected)


def _grade_json(spec: dict, output: str, judge_fn: Optional[Callable] = None, question: Optional[Question] = None) -> GradeResult:
    obj = _extract_json(output)
    if obj is None:
        return GradeResult(0.0, "json: 未找到可解析的 JSON 对象")
    misses = [k for k, v in spec.get("required", {}).items()
              if k not in obj or not _values_equal(obj[k], v)]
    if misses:
        return GradeResult(0.0,
                           f"json: 字段不符/缺失 {misses} (实际键: {list(obj)[:8]})")
    return GradeResult(1.0, "json: required 字段全部匹配")


def _grade_constraints(spec: dict, output: str, judge_fn: Optional[Callable] = None, question: Optional[Question] = None) -> GradeResult:
    lines = output.splitlines()
    non_empty = [ln for ln in lines if ln.strip()]
    checks: list[tuple[bool, str]] = []

    def add(cond: bool, label: str) -> None:
        checks.append((cond, label))

    text = output.strip()
    if "max_chars" in spec:
        add(len(text) <= int(spec["max_chars"]),
            f"字符数 ≤ {spec['max_chars']} (实际 {len(text)})")
    if "min_lines" in spec:
        add(len(non_empty) >= int(spec["min_lines"]),
            f"非空行 ≥ {spec['min_lines']} (实际 {len(non_empty)})")
    if "max_lines" in spec:
        add(len(non_empty) <= int(spec["max_lines"]),
            f"非空行 ≤ {spec['max_lines']} (实际 {len(non_empty)})")
    if "line_prefix" in spec:
        prefix = spec["line_prefix"]
        add(all(ln.replace(prefix, "", 1) != ln or ln == prefix for ln in non_empty)
            and all(ln.startswith(prefix) for ln in non_empty),
            f"每行以 {prefix!r} 开头")
    for pat in spec.get("must_match", []):
        add(re.search(pat, output, re.IGNORECASE) is not None,
            f"必须包含 {pat!r}")
    for pat in spec.get("must_not_match", []):
        add(re.search(pat, output, re.IGNORECASE) is None,
            f"禁止包含 {pat!r}")

    passed = sum(1 for ok, _ in checks if ok)
    detail = "; ".join(f"{label} → {'✓' if ok else '✗'}" for ok, label in checks)
    return GradeResult(_score_from_checks(passed, len(checks)), detail)


def _extract_code(output: str) -> str:
    m = re.search(r"```(?:python|py)?\s*(.*?)```", output, re.S)
    return m.group(1).strip() if m else output.strip()


def _grade_code_static(spec: dict, output: str, judge_fn: Optional[Callable] = None, question: Optional[Question] = None) -> GradeResult:
    code = _extract_code(output)
    checks: list[tuple[bool, str]] = []

    def add(cond: bool, label: str) -> None:
        checks.append((cond, label))

    if spec.get("must_compile"):
        try:
            ast.parse(code)
            add(True, "ast.parse 通过")
        except SyntaxError as e:
            add(False, f"ast.parse 失败: {e}")
    for token in spec.get("must_contain", []):
        add(token in code, f"包含 {token!r}")
    # 任一命中即可的写法集合 (比 must_contain 松, 用于"修法不唯一"的题,
    # 如空列表保护可以是 if not nums / len(nums)==0 / try-except 任一形态)
    for group in spec.get("must_contain_any", []):
        add(any(tok in code for tok in group),
            f"包含其一 {list(group)}")
    for token in spec.get("must_not_contain", []):
        add(token not in code, f"不包含 {token!r}")

    passed = sum(1 for ok, _ in checks if ok)
    detail = "; ".join(f"{label} → {'✓' if ok else '✗'}" for ok, label in checks)
    return GradeResult(_score_from_checks(passed, len(checks)), detail)


def _grade_code_exec(spec: dict, output: str, judge_fn: Optional[Callable] = None,
                     question: Optional[Question] = None) -> GradeResult:
    """V6.23i: 沙箱执行评分 (P2) — AST 白名单预检 + 受限子进程跑确定性 tests.

    替代"静态只验结构 + 裁判给分宽"的旧模式 (实测 10 档模型代码题全满分)。
    spec: {"tests": [{"code": "print(f(1))", "expect": "1"}, ...]}

    安全: 见 evaluation/sandbox.py 四层防御 (AST 白名单 / 进程隔离 /
    资源限制 / tests 是我们写的可信断言)。恶意代码静态预检直接 0 分不执行。
    """
    from evaluation.sandbox import evaluate_solution
    tests = spec.get("tests") or []
    if not tests:
        return GradeResult(0.0, "code_exec: 未配置 tests")
    res = evaluate_solution(output, tests)
    return GradeResult(res["score"], f"code_exec: {res['detail']}")


_TRUNCATE = 3000  # 送裁判前截断, 防超长输出撑爆 judge 上下文


async def _grade_llm_judge(spec: dict, output: str,
                           judge_fn: Optional[Callable],
                           question: Optional[Question] = None) -> GradeResult:
    if judge_fn is None:
        # V6.23i: 未提供裁判 = 裁判不可用 (不记 0 分拉低题目), 与故障同语义
        return GradeResult(0.0, "llm_judge: 未提供 judge_fn (不计入)",
                           unavailable=True)
    # 可选的硬性前置检查: must_match 未命中直接判 0 (防"格式对内容错")
    if spec.get("must_match"):
        m = re.search(str(spec["must_match"]), output, re.S)
        if m is None:
            return GradeResult(0.0, f"llm_judge: 硬性 {spec['must_match']!r} 未命中, 判 0")
    answer = output[:_TRUNCATE]
    result = await judge_fn(question=question, answer=answer, rubric=spec["rubric"])
    # V6.23e: judge_fn 返回 None = 裁判不可用 (解析失败/空返回/调用失败, 已重试)。
    # 标 unavailable → grade_question 重新归一化 (其余子项按剩余权重算), 不把
    # 裁判故障当 0 分拉低题目。生产实证: 裁判 JSON 截断 + 空返回致 14/144 题假
    # 0 分 (m4 code 维 0.64 vs 真实 ~0.9, 误判 m3.1-flash > m4)。
    if result is None:
        return GradeResult(0.0, "llm_judge: 裁判不可用 (judge_error, 不计入)",
                           unavailable=True)
    score, reason = result
    # 裁判可能返回 0..100, 归一化到 0..1
    score = max(0.0, min(1.0, float(score)))
    return GradeResult(score, f"llm_judge: {score:.2f} ({reason[:200]})")


JUDGE_TYPES = {
    "exact": _grade_exact,
    "regex": _grade_regex,
    "json": _grade_json,
    "constraints": _grade_constraints,
    "code_static": _grade_code_static,
    "code_exec": _grade_code_exec,
    "llm_judge": _grade_llm_judge,
}


async def grade_question(question: Question, output: str,
                         judge_fn: Optional[Callable] = None) -> GradeResult:
    """单题评分: grader 为 dict 或 list[dict], list 按各自 weight 加权合成.

    硬性失败 (sub-grader 带 "hard": true 且未通过) 直接整题 0 —
    用于"结构对但内容错"的防误判 (如 regex 硬闸 + llm_judge 软分)。
    """
    specs = question.grader if isinstance(question.grader, list) else [question.grader]
    total_w = sum(float(s.get("weight", 1.0)) for s in specs)
    if total_w <= 0:
        return GradeResult(0.0, "grader 权重和为 0")

    subs: list[GradeResult] = []
    weighted = 0.0
    avail_w = 0.0  # V6.23e: 仅统计可用子项的权重 (裁判故障子项不计入)
    for spec in specs:
        fn = JUDGE_TYPES.get(spec["type"])
        if fn is None:
            sub = GradeResult(0.0, f"未知 grader 类型: {spec['type']}")
        elif inspect.iscoroutinefunction(fn):
            sub = await fn(spec, output, judge_fn, question)
        else:  # 脚本类 grader 是同步函数
            sub = fn(spec, output, judge_fn, question)
        subs.append(sub)
        if spec.get("hard") and sub.score < 1.0:
            return GradeResult(0.0, f"硬性检查未过: {sub.detail}", subs)
        w = float(spec.get("weight", 1.0))
        if sub.unavailable:
            continue  # 裁判故障: 不拉低题目分, 剩余子项重新归一化
        weighted += sub.score * w
        avail_w += w

    score = weighted / avail_w if avail_w > 0 else 0.0
    detail = " | ".join(f"{s.score:.2f}: {s.detail}" for s in subs)
    # V6.23e: 全部子项都不可用 (如唯一 grader 是 llm_judge 且裁判故障) → 题目
    # 无法评分, 标 unavailable 让上层排除出维度计算 (不记 0 分)。
    if avail_w <= 0:
        return GradeResult(0.0, detail, subs, unavailable=True)
    return GradeResult(score, detail, subs)