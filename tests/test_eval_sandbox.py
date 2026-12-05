"""代码执行沙箱 (V6.23h P2) 测试 — AST 白名单 + 受限执行.

覆盖:
1. lint_code 拦截恶意代码 (import os/subprocess, eval/exec/open, dunder 链,
   getattr 绕过, 语法错误)
2. lint_code 放行正常算法代码 (白名单 stdlib import)
3. run_tests 正确解满分 / 错误解扣分 (部分分语义)
4. 死循环超时 → 该 test 失败 (不挂进程)
5. 空/无代码 → 0 分 (不执行)
"""

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


# ---------------------------------------------------------------- lint 拦截

def test_lint_blocks_dangerous_imports():
    from evaluation.sandbox import lint_code
    cases = [
        "import os\nos.system('id')",
        "import subprocess\nsubprocess.run(['ls'])",
        "from socket import socket",
        "import sys",
        "import importlib",
    ]
    for code in cases:
        ok, reason = lint_code(code)
        assert not ok, f"应拒绝: {code!r} — {reason}"


def test_lint_blocks_dangerous_builtins():
    from evaluation.sandbox import lint_code
    cases = [
        "eval('1+1')",
        "exec('print(1)')",
        "open('/etc/passwd')",
        "compile('1', 'x', 'eval')",
        "x = __import__('os')",
        "globals()",
        "getattr(__builtins__, 'eval')('1+1')",
        "setattr(object, 'x', 1)",
    ]
    for code in cases:
        ok, reason = lint_code(code)
        assert not ok, f"应拒绝: {code!r} — {reason}"


def test_lint_blocks_dunder_escape_chain():
    """经典沙箱逃逸: ().__class__.__bases__[0].__subclasses__()"""
    from evaluation.sandbox import lint_code
    ok, reason = lint_code("print(().__class__.__bases__[0].__subclasses__())")
    assert not ok, f"dunder 链应拒绝 — {reason}"
    ok2, _ = lint_code("x = obj.__globals__")
    assert not ok2


def test_lint_blocks_syntax_error():
    from evaluation.sandbox import lint_code
    ok, reason = lint_code("def f(:\n  pass")
    assert not ok and "语法错误" in reason


def test_lint_allows_algorithm_code():
    """正常算法代码 (白名单 import) 必须放行"""
    from evaluation.sandbox import lint_code
    good = (
        "from collections import OrderedDict\n"
        "import math, heapq\n"
        "def is_balanced(s):\n"
        "    pairs = {')': '(', ']': '[', '}': '{'}\n"
        "    stack = []\n"
        "    for c in s:\n"
        "        if c in '([{':\n"
        "            stack.append(c)\n"
        "        elif c in ')]}':\n"
        "            if not stack or stack.pop() != pairs[c]:\n"
        "                return False\n"
        "    return not stack\n"
    )
    ok, reason = lint_code(good)
    assert ok, f"正常代码被误拒: {reason}"


# ---------------------------------------------------------------- 执行语义

_BALANCED_TESTS = [
    {"code": "print(is_balanced('()[]{}'))", "expect": "True"},
    {"code": "print(is_balanced('([)]'))", "expect": "False"},
    {"code": "print(is_balanced(''))", "expect": "True"},
    {"code": "print(is_balanced('((('))", "expect": "False"},
    {"code": "print(is_balanced('a(b)c[d]'))", "expect": "True"},
]

_GOOD_BALANCED = (
    "def is_balanced(s):\n"
    "    pairs = {')': '(', ']': '[', '}': '{'}\n"
    "    stack = []\n"
    "    for c in s:\n"
    "        if c in '([{':\n"
    "            stack.append(c)\n"
    "        elif c in ')]}':\n"
    "            if not stack or stack.pop() != pairs[c]:\n"
    "                return False\n"
    "    return not stack\n"
)


def test_run_tests_correct_solution_full_score():
    from evaluation.sandbox import run_tests
    res = run_tests(_GOOD_BALANCED, _BALANCED_TESTS)
    assert res["passed"] == 5 and res["score"] == 1.0, (
        f"正确解应全过, 实际 {res['passed']}/{res['total']} {res['failures']}")


def test_run_tests_wrong_solution_partial_credit():
    """错误解 (只数括号不验类型/顺序) 被测试抓住"""
    from evaluation.sandbox import run_tests
    bad = "def is_balanced(s):\n    return s.count('(') == s.count(')')\n"
    res = run_tests(bad, _BALANCED_TESTS)
    assert res["passed"] < len(_BALANCED_TESTS), "错误解不应全过"
    assert res["score"] < 1.0


def test_run_tests_timeout_fails_test():
    from evaluation.sandbox import run_tests
    res = run_tests("while True:\n    pass",
                    [{"code": "print(1)", "expect": "1"}], timeout=2)
    assert res["passed"] == 0
    assert "超时" in res["failures"][0]["got"]


def test_evaluate_solution_extracts_and_lints():
    from evaluation.sandbox import evaluate_solution
    # 恶意输出 → 静态拒绝 (0 分), 不执行
    evil = "```python\nimport os\nos.system('id')\n```"
    res = evaluate_solution(evil, _BALANCED_TESTS)
    assert res["score"] == 0.0 and "静态预检拒绝" in res["detail"]

    # 正常输出 → 满分
    good_out = "```python\n" + _GOOD_BALANCED + "```"
    res2 = evaluate_solution(good_out, _BALANCED_TESTS)
    assert res2["score"] == 1.0, res2


def test_lru_solution_via_sandbox():
    """LRU 缓存: 正确实现对必须通过; list 模拟 (O(n)) 也能过功能测试 —
    本题测正确性, 复杂度由 llm_judge 把关 (组合 grader)."""
    from evaluation.sandbox import run_tests
    tests = [
        {"code": ("c = LRUCache(2)\nc.put(1, 1)\nc.put(2, 2)\n"
                  "print(c.get(1))\nc.put(3, 3)\nprint(c.get(2))\nprint(c.get(3))"),
         "expect": "1\n-1\n3"},
        {"code": ("c = LRUCache(1)\nc.put(1, 1)\nc.put(2, 2)\nprint(c.get(1))"),
         "expect": "-1"},
        {"code": ("c = LRUCache(2)\nc.put(1, 1)\nc.put(1, 10)\nprint(c.get(1))"),
         "expect": "10"},
    ]
    good = (
        "from collections import OrderedDict\n"
        "class LRUCache:\n"
        "    def __init__(self, capacity):\n"
        "        self.cap = capacity\n"
        "        self.d = OrderedDict()\n"
        "    def get(self, key):\n"
        "        if key not in self.d:\n"
        "            return -1\n"
        "        self.d.move_to_end(key)\n"
        "        return self.d[key]\n"
        "    def put(self, key, value):\n"
        "        if key in self.d:\n"
        "            self.d.move_to_end(key)\n"
        "        self.d[key] = value\n"
        "        if len(self.d) > self.cap:\n"
        "            self.d.popitem(last=False)\n"
    )
    res = run_tests(good, tests)
    assert res["passed"] == 3, f"LRU 正确解应全过: {res['failures']}"

    # 不维护顺序的错解 (简单 dict 无淘汰顺序) 应失败
    bad = (
        "class LRUCache:\n"
        "    def __init__(self, capacity):\n"
        "        self.cap = capacity\n"
        "        self.d = {}\n"
        "    def get(self, key):\n"
        "        return self.d.get(key, -1)\n"
        "    def put(self, key, value):\n"
        "        self.d[key] = value\n"
    )
    res2 = run_tests(bad, tests)
    assert res2["passed"] < 3, "无淘汰顺序的错解应被抓住"
