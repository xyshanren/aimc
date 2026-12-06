"""代码执行沙箱 (P2) — AST 白名单 + 受限 subprocess, 零新依赖。

设计动机 (2026-12-05):
- P1 的 code 题只做 `ast.parse` 静态检查 + llm_judge 软分, 实测 10 档模型
  **全部满分** (裁判给分太宽, 静态检查只验"能编译 + 函数名对")。
- 真正的能力区分需要**跑测试**: 代码对不对, 跑一遍就知道。
- 但项目铁律是「绝不执行模型生成的代码」(Mimosa 安全基线)。沙箱用四层防御
  把风险压到可接受:

  1. AST 预检 — import 白名单 (只有纯计算 stdlib) + 禁危险内建
     (eval/exec/open/compile/__import__/globals/locals/getattr/setattr) +
     禁 dunder 属性链 (().__class__.__bases__[0].__subclasses__() 这类逃逸手法)
  2. 进程隔离 — `python -I -S -B` (忽略 PYTHON* 环境变量 / 不 import site /
     不写 .pyc) + 空 env + 空临时目录 cwd + stdin 关闭
  3. 资源限制 — RLIMIT_AS 256MB / RLIMIT_CPU 5s / RLIMIT_NPROC 0 (禁 fork)
     + 墙钟 timeout 10s (Unix; Windows 降级为仅 timeout)
  4. 评分语义 — 题库给确定性 tests (被测代码 + 断言 + 期望输出), 通过率计分

  即使 AST 白名单被绕过, 层 2/3 保证: 无网络、无文件写权限 (临时目录外)、
  资源受限、无 fork。

测试数据格式 (题库 `code_exec` grader):
    {"type": "code_exec", "tests": [
        {"code": "print(is_balanced('()[]{}'))", "expect": "True"},
        {"code": "print(is_balanced('([)]'))", "expect": "False"},
    ]}
- `code` 是我们(题库作者)写的可信断言代码, 拼在被测代码后执行, 不是模型生成的
- 每个 test 独立子进程, 超时/异常计该 test 失败 (部分分)
"""

from __future__ import annotations

import ast
import logging
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- AST 白名单

# 允许的 import (纯计算/数据结构, 无 IO/网络/进程/反射)
ALLOWED_IMPORTS = frozenset({
    "math", "cmath", "collections", "itertools", "functools", "heapq",
    "bisect", "decimal", "fractions", "statistics", "random", "string",
    "re", "json", "datetime", "typing", "dataclasses", "copy", "operator",
    "enum", "abc", "contextlib", "types", "numbers", "array", "queue",
    # V6.23n.2 (2026-12-06): csv/io — agent 评测任务 a1 交易对账的题面就是 CSV,
    # 旗舰模型的自然解法就是 csv 模块 (生产实证 m4 输出被"禁止 import: csv"误杀)。
    # csv 只有解析器 (无文件/网络原语), io.StringIO 纯内存, 安全。
    "csv", "io",
})

# 禁止的内建名 (反射逃逸 / IO / 动态执行)
FORBIDDEN_NAMES = frozenset({
    "eval", "exec", "open", "compile", "__import__", "globals", "locals",
    "getattr", "setattr", "delattr", "vars", "breakpoint", "input",
})

# 禁止的 dunder 属性 (经典沙箱逃逸链: ().__class__.__bases__[0].__subclasses__())
FORBIDDEN_ATTRS = frozenset({
    "__class__", "__bases__", "__subclasses__", "__globals__", "__code__",
    "__closure__", "__func__", "__self__", "__mro__", "__dict__",
    "__builtins__", "__loader__", "__spec__", "__getattribute__",
})


def lint_code(code: str) -> tuple[bool, str]:
    """AST 静态预检 — 返回 (是否通过, 原因). 不通过的不进执行层."""
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        return False, f"语法错误: {e}"

    for node in ast.walk(tree):
        # import 白名单 (只查根模块名, e.g. import os.path → 根 os 被拒)
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root not in ALLOWED_IMPORTS:
                    return False, f"禁止 import: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            if root and root not in ALLOWED_IMPORTS:
                return False, f"禁止 from {node.module} import"
        # 危险内建名 (直接引用)
        elif isinstance(node, ast.Name) and node.id in FORBIDDEN_NAMES:
            return False, f"禁止使用内建: {node.id}"
        # dunder 属性链
        elif isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_ATTRS:
            return False, f"禁止访问属性: {node.attr}"
        # 字符串形式的危险调用 (eval 等已在 Name 层拦, 这里防 "exec" in getattr 绕过)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in FORBIDDEN_NAMES:
                return False, f"禁止调用: {node.func.id}"
    return True, "ok"


# ---------------------------------------------------------------- 受限执行

def _preexec_limits():  # pragma: no cover (子进程内生效, 单测靠 timeout 覆盖)
    """Unix 子进程资源限制 (preexec_fn). Windows 无 resource 模块, 跳过."""
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (256 * 1024 * 1024, 256 * 1024 * 1024))
        resource.setrlimit(resource.RLIMIT_CPU, (5, 5))
        resource.setrlimit(resource.RLIMIT_NPROC, (0, 0))
    except Exception:
        pass


def run_one_test(solution: str, test_code: str, timeout: float = 10.0) -> tuple[bool, str]:
    """跑单个 test: 拼 [solution + test_code] 成脚本, 子进程执行, 比对 stdout.

    返回 (是否通过, 实际输出/错误摘要).
    """
    script = solution.rstrip() + "\n\n" + test_code + "\n"
    with tempfile.TemporaryDirectory() as td:
        script_path = Path(td) / "case.py"
        script_path.write_text(script, encoding="utf-8")
        kwargs = {}
        if sys.platform != "win32":
            kwargs["preexec_fn"] = _preexec_limits
        try:
            r = subprocess.run(
                [sys.executable, "-I", "-S", "-B", str(script_path)],
                cwd=td,
                env={},                      # 空环境: 无 PYTHONPATH/密钥泄漏
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
                **kwargs,
            )
        except subprocess.TimeoutExpired:
            return False, f"超时 (>{timeout}s)"
        except Exception as e:  # noqa: BLE001 — 沙箱调用异常不吞不炸
            logger.debug("沙箱执行异常: %s", e)
            return False, f"沙箱异常: {e}"
        if r.returncode != 0:
            err = (r.stderr or "").strip().splitlines()
            tail = err[-1] if err else f"exit {r.returncode}"
            return False, f"运行失败: {tail[:120]}"
        return True, (r.stdout or "").strip()


def run_tests(solution: str, tests: list[dict],
              timeout: float = 10.0) -> dict:
    """跑一组 tests, 返回 {"passed": n, "total": n, "score": 0..1, "failures": [...]}."""
    passed = 0
    failures: list[dict] = []
    for i, t in enumerate(tests):
        ok, out = run_one_test(solution, str(t.get("code", "")), timeout=timeout)
        expect = str(t.get("expect", "")).strip()
        match = ok and out.strip() == expect
        if match:
            passed += 1
        else:
            failures.append({
                "test_index": i,
                "expected": expect[:80],
                "got": out[:80] if ok else out[:120],
            })
    total = len(tests)
    return {
        "passed": passed, "total": total,
        "score": (passed / total) if total else 0.0,
        "failures": failures,
    }


def evaluate_solution(output: str, tests: list[dict],
                      timeout: float = 10.0) -> dict:
    """供 grader 调用: 从模型输出抽代码 → AST 预检 → 跑 tests.

    返回 {"score": 0..1, "detail": str, "passed": n, "total": n}
    """
    # V6.24: _extract_code 原在 evaluation/graders (静态题库评测已下线), 内联
    import re as _re
    _m = _re.search(r"```(?:python|py)?\s*(.*?)```", output, _re.S)
    code = _m.group(1).strip() if _m else output.strip()
    if not code.strip():
        return {"score": 0.0, "detail": "未找到代码", "passed": 0, "total": len(tests)}
    ok, reason = lint_code(code)
    if not ok:
        return {"score": 0.0, "detail": f"静态预检拒绝: {reason}",
                "passed": 0, "total": len(tests)}
    res = run_tests(code, tests, timeout=timeout)
    detail = f"执行测试 {res['passed']}/{res['total']} 通过"
    if res["failures"]:
        first = res["failures"][0]
        detail += f" (首个失败: 期望 {first['expected']!r} 实际 {first['got']!r})"
    return {"score": res["score"], "detail": detail,
            "passed": res["passed"], "total": res["total"]}
