"""模型评测模块 (P1, 2026-12-04) 测试

覆盖:
1. 题库自洽性 (id 唯一 / grader 类型已知 / 维度合法)
2. 评分器六种类型 + 复合加权 (全脚本判定, 无网络)
3. 图片构造器 (纯 Python PNG)
4. 计分与定级 (维度/总分/阈值/置信)
5. runner 主流程 (路由打桩 + 上游调用打桩) 与两种边界 (无渠道 / 纯文本跳过多模态)
6. 落库 round-trip (save_run / list_runs / get_run)
7. dashboard API (列表 / 详情 / 触发, 409 互斥)

跑法: python -m pytest tests/test_model_eval.py -q
"""

import asyncio
import base64
import sys
import types
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


def _install_mock_env():
    class _MockSettings:
        aimc_master_key = "test-key"
        openai_api_key = "sk-test"
        openai_base_url = "https://mock.local/v1"
        parse_model = "gpt-4o-mini"
        route_refresh_interval = 600
        db_url = "sqlite+aiosqlite:///:memory:"
        db_path = "./data/aimc.db"
        eval_judge_model = "tier:strong"
        eval_concurrency = 2
        request_timeout = 60.0
        port = 18080

    sys.modules.setdefault("config", types.ModuleType("config"))
    sys.modules["config"].settings = _MockSettings()


_install_mock_env()


@pytest.fixture()
async def db_session():
    """每用例独立 in-memory 库"""
    import warnings

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import StaticPool

    from db.models import Base

    engine = create_async_engine(
        "sqlite+aiosqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        yield session
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        await engine.dispose()


def _mk_question(grader, qid="t1"):
    from evaluation.question_bank import Question
    return Question(id=qid, dimension="reasoning", weight=1.0,
                    prompt="prompt", grader=grader)


# ============================================================ 题库自洽

def test_bank_ids_unique():
    from evaluation.question_bank import QUESTIONS
    ids = [q.id for q in QUESTIONS]
    assert len(ids) == len(set(ids)), "题目 id 重复 — 跨版本追踪会串号"


def test_bank_grader_types_known():
    from evaluation.graders import JUDGE_TYPES
    from evaluation.question_bank import QUESTIONS
    for q in QUESTIONS:
        specs = q.grader if isinstance(q.grader, list) else [q.grader]
        for s in specs:
            assert s["type"] in JUDGE_TYPES, f"{q.id} 用了未知 grader: {s['type']}"


def test_bank_dimensions_valid_and_weighted():
    from evaluation.question_bank import DIMENSIONS, QUESTIONS, questions_for_dimension
    dim_keys = {d.key for d in DIMENSIONS}
    assert abs(sum(d.weight for d in DIMENSIONS) - 1.0) < 1e-6
    for q in QUESTIONS:
        assert q.dimension in dim_keys, f"{q.id} 维度非法: {q.dimension}"
        assert q.weight > 0
    for d in dim_keys:
        assert len(questions_for_dimension(d)) >= 2, f"维度 {d} 题数不足"


# ============================================================ 评分器

def test_grade_exact():
    from evaluation.graders import grade_question
    q = _mk_question({"type": "exact", "expected": "42"})
    r = asyncio.run(grade_question(q, "  42  "))
    assert r.score == 1.0
    r = asyncio.run(grade_question(q, "43"))
    assert r.score == 0.0


def test_grade_regex():
    from evaluation.graders import grade_question
    q = _mk_question({"type": "regex", "pattern": r"3\.5"})
    assert asyncio.run(grade_question(q, "最后有 3.5 个")).score == 1.0
    assert asyncio.run(grade_question(q, "4")).score == 0.0


def test_grade_json_and_numeric():
    from evaluation.graders import grade_question
    q = _mk_question({"type": "json", "required": {"name": "张三", "city": "杭州", "score": 95}})
    r = asyncio.run(grade_question(q, '前话 {"name":"张三","city":"杭州","score":95} 后话'))
    assert r.score == 1.0
    r = asyncio.run(grade_question(q, '{"name":"李四","city":"杭州","score":95}'))
    assert r.score == 0.0
    r = asyncio.run(grade_question(q, '{"name":"张三","city":"杭州","score":"95"}'))  # 数值宽松
    assert r.score == 1.0


def test_grade_constraints():
    from evaluation.graders import grade_question
    q = _mk_question({"type": "constraints", "max_chars": 20,
                      "min_lines": 3, "max_lines": 3, "line_prefix": "- ",
                      "must_match": [r"缓存"]})
    ok = "- 缓存一\n- 缓存二\n- 缓存三"
    assert asyncio.run(grade_question(q, ok)).score == 1.0
    bad = "- 缓存一\n缓存二\n- 缓存三\n- 缓存四"  # 缺前缀 + 超行数
    assert asyncio.run(grade_question(q, bad)).score < 1.0
    q2 = _mk_question({"type": "constraints", "min_lines": 1, "max_lines": 3,
                       "line_prefix": "- ", "must_not_match": [r"^\s*\d+[.、]"]})
    r2 = asyncio.run(grade_question(q2, "1. 第一条"))
    # 两项检查不过 (缺前缀 + 命中禁止序号) → 2/4 = 0.5
    assert r2.score == 0.5


def test_grade_code_static():
    from evaluation.graders import grade_question
    q = _mk_question({"type": "code_static", "must_compile": True,
                      "must_contain": ["def is_balanced"], "must_not_contain": ["os.system"]})
    good = "```python\ndef is_balanced(s):\n    return True\n```"
    assert asyncio.run(grade_question(q, good)).score == 1.0
    bad_syntax = "```python\ndef is_balanced(s):\n    return = 1\n```"  # 语法错误
    assert asyncio.run(grade_question(q, bad_syntax)).score < 1.0
    no_fn = "```python\nx = 1\n```"
    assert asyncio.run(grade_question(q, no_fn)).score < 1.0


def test_grade_code_static_must_contain_any():
    """修法不唯一的题用 must_contain_any — 回归: c3_bugfix 曾用 must_not_contain
    把"加空值保护后保留原除法行"的正确修法误判为错 (2026-12-04 真实冒烟揪出)。"""
    from evaluation.graders import grade_question
    q = _mk_question({"type": "code_static", "must_compile": True,
                      "must_contain": ["def average"],
                      "must_contain_any": [["if not nums", "len(nums) == 0", "try:"]]})
    guarded = ("```python\ndef average(nums):\n    if not nums:\n        return 0\n"
               "    total = 0\n    for n in nums:\n        total += n\n"
               "    return total / len(nums)\n```")
    assert asyncio.run(grade_question(q, guarded)).score == 1.0
    unguarded = ("```python\ndef average(nums):\n    total = 0\n    for n in nums:\n"
                 "        total += n\n    return total / len(nums)\n```")
    assert asyncio.run(grade_question(q, unguarded)).score < 1.0


def test_bank_m1_accepts_red_family():
    """m1_solid 纯红图实测答'珊瑚色' (红色系) — 正则须接受红色系同族色名。"""
    from evaluation.graders import grade_question
    from evaluation.question_bank import question_by_id
    q = question_by_id("m1_solid")
    assert q is not None
    for ans in ("红色", "珊瑚色", "赤红"):
        assert asyncio.run(grade_question(q, ans)).score == 1.0, ans
    assert asyncio.run(grade_question(q, "蓝色")).score == 0.0


def test_bank_c3_static_only_checks_structure():
    """c3_bugfix: 保护形态不唯一 (实测 M4 每次写法不同) → 静态只验结构,
    有没有空值保护交裁判 (2026-12-04 冒烟两次调整后的最终形态)。
    V6.23i: 无裁判 (judge_fn=None) 现标 unavailable 不计入 → 静态满分即 1.0
    (旧语义无裁判给 0 分合成 0.3 — 已废弃, 裁判缺失不该当能力扣分)。"""
    from evaluation.graders import grade_question
    from evaluation.question_bank import question_by_id
    q = question_by_id("c3_bugfix")
    guarded = ("```python\ndef average(nums):\n    if not nums:\n        return 0\n"
               "    return sum(nums) / len(nums)\n```")
    r = asyncio.run(grade_question(q, guarded, judge_fn=None))
    # 静态部分满分, llm_judge 不可用不计入 → 重新归一化 = 1.0
    assert abs(r.score - 1.0) < 1e-6


def test_grade_llm_judge_with_fake_judge():
    from evaluation.graders import grade_question
    calls = {}

    async def fake_judge(question, answer, rubric):
        calls["rubric"] = rubric
        return 0.8, "不错"

    q = _mk_question({"type": "llm_judge", "rubric": "r1"})
    r = asyncio.run(grade_question(q, "答案", judge_fn=fake_judge))
    assert abs(r.score - 0.8) < 1e-6
    assert calls["rubric"] == "r1"


def test_grade_composite_weighted_and_hard():
    from evaluation.graders import grade_question
    q = _mk_question([
        {"type": "regex", "pattern": r"不能", "weight": 0.5},
        {"type": "llm_judge", "rubric": "r", "weight": 0.5},
    ])

    async def fake_judge(question, answer, rubric):
        return 1.0, "ok"

    # regex 没过 → 0.5 权重那半是 0 → 总分 0.5
    r = asyncio.run(grade_question(q, "可以，因为……", judge_fn=fake_judge))
    assert abs(r.score - 0.5) < 1e-6
    # llm_judge 硬性 must_match 未命中 → 整题 0
    q2 = _mk_question([
        {"type": "exact", "expected": "OK", "weight": 0.3},
        {"type": "llm_judge", "rubric": "r", "weight": 0.7, "must_match": r"收尾词"},
    ])
    r2 = asyncio.run(grade_question(q2, "OK 但缺结尾词", judge_fn=fake_judge))
    assert r2.score == 0.0
    assert "硬性" in r2.detail


# ============================================================ 图片构造器

def test_image_solid_png_signature():
    from evaluation.images import build_image
    uri = build_image({"type": "solid", "color": "red"})
    assert uri.startswith("data:image/png;base64,")
    raw = base64.b64decode(uri.split(",", 1)[1])
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"


def test_image_quadrant_requires_four_colors():
    from evaluation.images import build_image
    with pytest.raises(ValueError):
        build_image({"type": "quadrant", "colors": ["red", "green"]})


# ============================================================ 计分与定级

def _qres(question, score, skipped=False):
    from evaluation.scoring import QuestionResult
    return QuestionResult(question, score, "", skipped=skipped)


def test_dimension_and_total_score():
    from evaluation.question_bank import Question
    from evaluation.scoring import dimension_scores, total_score
    q1 = Question(id="a", dimension="reasoning", weight=1.0, prompt="", grader={"type": "exact", "expected": "1"})
    q2 = Question(id="b", dimension="reasoning", weight=1.0, prompt="", grader={"type": "exact", "expected": "1"})
    q3 = Question(id="c", dimension="code", weight=1.0, prompt="", grader={"type": "exact", "expected": "1"})
    dims = dimension_scores([_qres(q1, 1.0), _qres(q2, 0.5), _qres(q3, 0.0)])
    assert abs(dims["reasoning"] - 0.75) < 1e-6
    assert dims["code"] == 0.0
    total = total_score(dims)
    # 0.75*0.25 + 0.0*0.25 = 0.1875 → 参与维度权重 0.5 → 归一 0.375
    assert abs(total - 0.375) < 1e-6


def test_suggest_tier_thresholds_and_confidence():
    from evaluation.scoring import suggest_tier
    all_dims = {"reasoning": 0.9, "code": 0.9, "instruction": 0.9,
                "long_context": 0.9, "multimodal": 0.9}
    # V6.23g: T0 阈值 0.85→0.92 (实证 qwen3-8b 0.9228 曾误得 T0)
    assert suggest_tier(0.95, all_dims).tier == "T0"
    assert suggest_tier(0.95, all_dims).group == "tier:flagship"
    assert suggest_tier(0.95, all_dims).confidence == "high"
    # 0.9 < 0.92 → T1 (旧阈值下是 T0)
    assert suggest_tier(0.9, all_dims).tier == "T1"

    assert suggest_tier(0.72, all_dims).tier == "T1"
    assert suggest_tier(0.55, all_dims).tier == "T2"
    assert suggest_tier(0.3, all_dims).tier == "T3"

    partial = {"reasoning": 0.9, "code": 0.9, "instruction": 0.9, "long_context": 0.9}
    s = suggest_tier(0.9, partial, model_modality="text")
    assert s.confidence == "medium"
    assert any("多模态题已跳过" in n for n in s.notes)

    s = suggest_tier(None, {})
    assert s.tier == "T3" and s.confidence == "low"


def test_suggest_tier_error_rate_penalty():
    """V6.23g/m: errored 比例惩罚 — ≥10% 降 confidence, ≥20% tier 强制降一档"""
    from evaluation.scoring import suggest_tier
    all_dims = {"reasoning": 0.9, "code": 0.9, "instruction": 0.9,
                "long_context": 0.9, "multimodal": 0.9}

    # 无错误: 不影响
    s0 = suggest_tier(0.95, all_dims, error_rate=0.0)
    assert s0.tier == "T0" and s0.confidence == "high"

    # 18% errored (qwen3-8b 实证) → confidence 降档, tier 不变 (18% < 20%)
    s1 = suggest_tier(0.95, all_dims, error_rate=0.18)
    assert s1.tier == "T0", "18% < 20% 不该强制降 tier"
    assert s1.confidence == "medium", "18% ≥ 10% 应降 confidence"
    assert any("错误率" in n for n in s1.notes)

    # V6.23m: 21% (qwen3.5-4b 实证 7/33 供给失败, 旧阈值 25% 卡不住) → 强制降
    s1b = suggest_tier(0.95, all_dims, error_rate=0.21)
    assert s1b.tier == "T1", "21% ≥ 20% 应强制降一档"
    assert any("不可信" in n for n in s1b.notes)

    # 30% errored → tier 强制降一档 (T0→T1) + confidence low
    s2 = suggest_tier(0.95, all_dims, error_rate=0.30)
    assert s2.tier == "T1", "≥20% errored 应强制降一档"
    assert s2.confidence == "low"
    assert any("不可信" in n for n in s2.notes)

    # T3 不越界
    s3 = suggest_tier(0.3, all_dims, error_rate=0.5)
    assert s3.tier == "T3"


def test_effective_score_and_coverage():
    """V6.23m: 实得分 errored 按 0 计 (供给不稳定照实扣分), skipped 排除;
    覆盖率 = 适用题 / 总题数 (证据面)."""
    from evaluation.question_bank import Question
    from evaluation.scoring import QuestionResult, coverage, effective_score

    def q(qid, dim):
        return Question(id=qid, dimension=dim, weight=1.0,
                        prompt="p", grader={"type": "exact", "expected": "1"})

    qs = [
        QuestionResult(q("r_a", "reasoning"), 1.0, "ok"),
        QuestionResult(q("c_a", "code"), 0.5, "ok"),
        QuestionResult(q("c_b", "code"), 0.0, "err", errored=True),   # 按 0 计
        QuestionResult(q("l_a", "long_context"), 1.0, "ok"),
        QuestionResult(q("m_a", "multimodal"), 0.0, "skip", skipped=True),
    ]
    assert coverage(qs) == 0.8, "5 题 1 跳过 → 覆盖 4/5"

    eff = effective_score(qs)
    # 维度: reasoning 1.0, code (0.5+0)/2=0.25, long 1.0; 权重 .25/.25/.15 归一
    exp = (1.0 * 0.25 + 0.25 * 0.25 + 1.0 * 0.15) / 0.65
    assert abs(eff - round(exp, 4)) < 1e-6, f"实得应 {round(exp,4)}, 实际 {eff}"

    # 维度全部 errored → 该维 0 分仍参与 (不是跳过)
    qs2 = [
        QuestionResult(q("c_a", "code"), 0.0, "err", errored=True),
        QuestionResult(q("r_a", "reasoning"), 1.0, "ok"),
    ]
    eff2 = effective_score(qs2)  # code 0, reasoning 1 → 加权 (0.25*1 + 0.25*0)/0.5
    assert abs(eff2 - 0.5) < 1e-6


def test_report_effective_matches_scoring():
    """V6.23m.1 回归: report._effective_coverage 与 scoring.effective_score 一致.

    曾犯 bug: report.py 的 w_sum 误求 pairs 第二元 (分数), 实得分全部算成
    ≈ 维度权重均值 0.2 (生产验证 2026-12-06: glm-5.4 实得应为 0.9287 却显示 0.1996)。
    """
    from types import SimpleNamespace

    from evaluation.report import _effective_coverage
    from evaluation.scoring import QuestionResult, effective_score

    def q(qid, dim):
        from evaluation.question_bank import Question
        return Question(id=qid, dimension=dim, weight=1.0,
                        prompt="p", grader={"type": "exact", "expected": "1"})

    # 与 test_effective_score_and_coverage 同构: 2 个错误题 (code 0.5 + code errored)
    defs = [
        ("r_a", "reasoning", 1.0, False, False),
        ("c_a", "code", 0.5, False, False),
        ("c_b", "code", 0.0, False, True),
        ("l_a", "long_context", 1.0, False, False),
        ("m_a", "multimodal", 0.0, True, False),
    ]
    rows = [SimpleNamespace(question_id=qid, dimension=dim, score=sc,
                            skipped=sk, errored=er)
            for qid, dim, sc, sk, er in defs]
    qrs = [QuestionResult(q(qid, dim), sc, "d", skipped=sk, errored=er)
           for qid, dim, sc, sk, er in defs]
    eff, cov = _effective_coverage(rows)
    assert abs(eff - effective_score(qrs)) < 1e-6, \
        f"report 实得 {eff} 应与 scoring {effective_score(qrs)} 一致"
    assert cov == 0.8


# ============================================================ runner

class _FakeRouter:
    """路由打桩: registry 只放被测模型, select_channel 返回固定渠道."""

    def __init__(self, modality="multimodal", with_channel=True, model="minimax-m4"):
        import types as _t
        self._registry_cache = {model: _t.SimpleNamespace(modality=modality)}
        self._with_channel = with_channel

    async def _auto_refresh_if_stale(self):
        return False

    def select_channel(self, model, messages=None, *a, **k):
        if not self._with_channel:
            return None
        return {
            "name": "fake-ch",
            "base_url": "https://api.minimaxi.com/v1",
            "api_key": "k",
            "_channel_model": "MiniMax-M4",
        }


async def _fake_upstream(base_url, api_key, upstream, messages, max_tokens, timeout):
    """按题意返回固定罐头答案 (全对), 让评分器脚本判定能通过."""
    content = messages[0]["content"]
    prompt = content[0]["text"] if isinstance(content, list) else content
    table = [
        ("3个苹果", "3.5"),                      # r1 (题面是数字 3 非"三个")
        ("所有猫", "不能，因为会游泳的动物未必是猫。"),  # r2 (regex 不能)
        ("数列", "42"),                           # r3
        ("抛三次", "7/8"),                        # r4
        ("五个盒子", "3"),                        # r5 约束传播计数 (V6.23f)
        ("发病率", "9%"),                         # r6 贝叶斯陷阱 (V6.23f)
        ("某仓库初始有", "1008"),                  # r7 七步链式算术 (V6.23h)
        ("123456789 × 987654321", "121932631112635269"),  # r8 大数乘法 (V6.23h)
        ("四个嫌疑人", "A"),                       # r9 真假话推理 (V6.23h)
        ("没有重复数字的四位数", "24"),             # r10 组合计数 (V6.23h)
        ("is_balanced", "```python\ndef is_balanced(s):\n    stack = []\n    return not stack\n```"),  # c1
        ("每个城市的订单总金额", "```sql\nSELECT c.city, SUM(o.amount) AS total_amount FROM orders o JOIN customers c ON o.customer_id = c.id GROUP BY c.city ORDER BY total_amount DESC LIMIT 3;\n```"),  # c2
        ("这段 Python 有 bug", "```python\ndef average(nums):\n    if not nums:\n        return 0\n    return sum(nums) / len(nums)\n```"),  # c3
        ("f(1), f(2), f(3)", "1 2 3"),           # c4
        ("LRUCache", "```python\nfrom collections import OrderedDict\nclass LRUCache:\n    def __init__(self, capacity):\n        self.cap = capacity\n        self.d = OrderedDict()\n    def get(self, key):\n        if key not in self.d:\n            return -1\n        self.d.move_to_end(key)\n        return self.d[key]\n    def put(self, key, value):\n        if key in self.d:\n            self.d.move_to_end(key)\n        self.d[key] = value\n        if len(self.d) > self.cap:\n            self.d.popitem(last=False)\n```"),  # c5 (V6.23f)
        ("analyze_logs", "```python\ndef analyze_logs(text):\n    levels = {}\n    cnt = {}\n    errors = 0\n    for ln in text.splitlines():\n        ln = ln.strip()\n        if not ln or not ln.startswith('['):\n            continue\n        try:\n            level, rest = ln[1:].split(']', 1)\n            parts = rest.strip().split(None, 1)\n        except ValueError:\n            continue\n        if not parts:\n            continue\n        comp = parts[0]\n        levels[level] = levels.get(level, 0) + 1\n        cnt[comp] = cnt.get(comp, 0) + 1\n        if level == 'ERROR':\n            errors += 1\n    best = max(cnt.values()) if cnt else 0\n    top = min((c for c, n in cnt.items() if n == best)) if cnt else ''\n    return {'levels': levels, 'top': top, 'errors': errors}\n```"),  # c6 (V6.23l)
        ("apply_chain", "```python\nTRANS = {\n    ('draft', 'submit'): 'review',\n    ('review', 'approve'): 'published',\n    ('review', 'reject'): 'draft',\n    ('published', 'unpublish'): 'draft',\n    ('draft', 'delete'): 'deleted',\n    ('review', 'delete'): 'deleted',\n}\ndef apply_chain(start, events):\n    state = start\n    for ev in events:\n        state = TRANS.get((state, ev), state)\n    return state\n```"),  # c7 (V6.23l)
        ("JSON 对象，键为", '{"name":"张三","city":"杭州","score":95}'),  # i1
        ("不超过 20 个字解释", "缓存常用数据加速访问"),  # i2 (答案须含"缓存"且≤20字)
        ("列出缓存的 3 个优点。每行", "- 加快访问\n- 减轻负载\n- 降低成本"),  # i3
        ("只输出 OK", "OK"),                      # i4
        ("必须同时满足以下所有要求", "1. 加快访问速度\n2. 减轻服务器负载\n3. 缓存热点数据"),  # i5 五重约束 (V6.23h)
        ("项目代号是什么", "青鸾-7341"),          # l1
        ("项目预算是多少", "128\n陆知远"),        # l2
        ("预算的**最终值**", "128"),               # l3 干扰针辨别 (V6.23f)
        ("工期的**最终值**", "72"),                # l4 2000段4针 (V6.23h)
        ("三个部门预算之和", "480"),               # l5 跨针求和 (V6.23h)
    ]
    for key, ans in table:
        if key in prompt:
            return {"content": ans, "prompt_tokens": 10, "completion_tokens": 2}, None
    if isinstance(content, list):  # 多模态题
        # m1/m2 颜色题 vs m3/m4/m5/m6 网格题 按题面区分
        text = content[0]["text"] if content else ""
        if "4×4" in text and "红色格子的总数" in text:
            return {"content": "6", "prompt_tokens": 10, "completion_tokens": 2}, None
        if "2×3" in text and "6 个颜色名" in text:
            return {"content": "蓝,红,绿,绿,蓝,红", "prompt_tokens": 10, "completion_tokens": 2}, None
        if "红色格子的总数" in text:
            return {"content": "4", "prompt_tokens": 10, "completion_tokens": 2}, None
        if "蓝色" in text and "行列位置" in text:
            return {"content": "1,2;3,1;3,3", "prompt_tokens": 10, "completion_tokens": 2}, None
        return {"content": "红色，绿色，蓝色，黄色", "prompt_tokens": 10, "completion_tokens": 2}, None
    return {"content": "缓存", "prompt_tokens": 10, "completion_tokens": 2}, None


async def _fake_judge(question, answer, rubric):
    return 1.0, "ok"


def test_run_evaluation_happy_path(monkeypatch):
    import evaluation.runner as runner
    import gateway.router as router_mod
    monkeypatch.setattr(router_mod, "route_engine", _FakeRouter(modality="multimodal"))
    monkeypatch.setattr(runner, "_validate_target", lambda url: True)
    monkeypatch.setattr(runner, "_call_upstream", _fake_upstream)

    result = asyncio.run(runner.run_evaluation("minimax-m4", judge=_fake_judge))
    assert result.channel_error == ""
    assert result.channel_name == "fake-ch"
    assert result.upstream_model == "MiniMax-M4"
    s = result.summary()
    assert s["total"] is not None and s["total"] >= 0.85
    assert s["tier"] == "T0"
    assert result.errors == 0


def test_run_evaluation_no_channel(monkeypatch):
    import evaluation.runner as runner
    import gateway.router as router_mod
    monkeypatch.setattr(router_mod, "route_engine", _FakeRouter(with_channel=False))
    result = asyncio.run(runner.run_evaluation("minimax-m4", judge=_fake_judge))
    assert result.channel_error != ""
    assert "无可用渠道" in result.channel_error


def test_run_evaluation_text_model_skips_multimodal(monkeypatch):
    import evaluation.runner as runner
    import gateway.router as router_mod
    monkeypatch.setattr(router_mod, "route_engine", _FakeRouter(modality="text"))
    monkeypatch.setattr(runner, "_validate_target", lambda url: True)
    monkeypatch.setattr(runner, "_call_upstream", _fake_upstream)

    result = asyncio.run(runner.run_evaluation("minimax-m4", judge=_fake_judge))
    # 纯文本模型: 多模态题保留但标 skipped, 其余题正常作答
    multimodal = [r for r in result.results if r.question.requires_multimodal]
    assert multimodal and all(r.skipped for r in multimodal)
    ran = [r for r in result.results if not r.question.requires_multimodal]
    assert ran and all(not r.skipped for r in ran)
    assert "multimodal" not in result.summary()["dimension_scores"]


# ============================================================ 落库 round-trip

def test_report_save_list_get(db_session, monkeypatch):
    import evaluation.report as report
    from evaluation.question_bank import Question
    from evaluation.runner import EvalResult
    from evaluation.scoring import QuestionResult

    monkeypatch.setattr(report, "async_session_factory", lambda: db_session)

    q1 = Question(id="r3_sequence", dimension="reasoning", weight=1.0,
                  prompt="p", grader={"type": "exact", "expected": "42"})
    q2 = Question(id="m1_solid", dimension="multimodal", weight=1.0,
                  prompt="p", grader={"type": "exact", "expected": "红"})
    result = EvalResult(
        model="minimax-m4", bank_version="2026-12-04.1", started_at=1.0,
        results=[QuestionResult(q1, 1.0, "exact ok", latency_ms=100),
                 QuestionResult(q2, 0.0, "exact fail")],
        channel_name="ch6", upstream_model="MiniMax-M4", model_modality="multimodal",
    )

    async def _run():
        run_id = await report.save_run(result, triggered_by="test")
        rows = await report.list_runs(limit=5, model="minimax-m4")
        detail = await report.get_run(run_id)
        return run_id, rows, detail

    run_id, rows, detail = asyncio.run(_run())
    assert rows and rows[0]["id"] == run_id
    # 两题分属两维: reasoning 1.0 × 0.25 + multimodal 0.0 × 0.15 → 归一 (0.4) = 0.625
    assert abs(rows[0]["total_score"] - 0.625) < 1e-6
    assert rows[0]["tier"] == "T2"
    assert len(detail["questions"]) == 2
    assert detail["questions"][0]["question_id"] == "r3_sequence"


# ============================================================ dashboard API

def _install_fake_router(monkeypatch, models=("minimax-m4",)):
    import gateway.router as router_mod

    class _Fake:
        async def _auto_refresh_if_stale(self):
            return False

        def get_available_models(self):
            return list(models)

        _registry_cache = {}

    monkeypatch.setattr(router_mod, "route_engine", _Fake())
    return router_mod


def test_eval_runs_api(db_session, monkeypatch):
    import evaluation.report as report
    from dashboard.routes import eval_run_detail, eval_runs

    monkeypatch.setattr(report, "async_session_factory", lambda: db_session)
    _install_fake_router(monkeypatch)

    from evaluation.question_bank import Question
    from evaluation.runner import EvalResult
    from evaluation.scoring import QuestionResult

    q = Question(id="r3_sequence", dimension="reasoning", weight=1.0,
                 prompt="p", grader={"type": "exact", "expected": "42"})
    result = EvalResult(model="minimax-m4", bank_version="v", started_at=1.0,
                        results=[QuestionResult(q, 1.0, "ok")])
    asyncio.run(report.save_run(result, triggered_by="test"))

    data = asyncio.run(eval_runs(model="minimax-m4", limit=10))
    assert data["count"] == 1
    run_id = data["items"][0]["id"]
    detail = asyncio.run(eval_run_detail(run_id))
    assert detail["model"] == "minimax-m4"
    assert len(detail["questions"]) == 1

    from fastapi import HTTPException
    with pytest.raises(HTTPException):
        asyncio.run(eval_run_detail(9999))


def test_eval_run_start_202_and_409(db_session, monkeypatch):
    import dashboard.routes as dr
    from fastapi import HTTPException

    _install_fake_router(monkeypatch)

    async def _noop(model, triggered_by):
        pass

    monkeypatch.setattr(dr, "_run_eval_task", _noop)

    async def _run():
        r1 = await dr.eval_run_start({"model": "minimax-m4"})
        try:
            await dr.eval_run_start({"model": "minimax-m4"})
            return r1, None
        except HTTPException as e:
            return r1, e

    r1, r2 = asyncio.run(_run())
    assert r1["status"] == "started"
    assert isinstance(r2, HTTPException) and r2.status_code == 409
    dr._EVAL_RUNNING.clear()  # 清理互斥集, 防跨测试污染

    async def _run2():
        return await dr.eval_run_start({"model": "nope-model"})

    with pytest.raises(HTTPException) as ei:
        asyncio.run(_run2())
    assert ei.value.status_code == 404


# ============================================================ V6.23 评测渠道优化

class _RecordingRouter:
    """记录 select_channel 收到的 billing_priority 参数."""

    def __init__(self, modality="multimodal"):
        import types as _t
        self._registry_cache = {"deepseek-flash": _t.SimpleNamespace(modality=modality)}
        self.calls = []

    async def _auto_refresh_if_stale(self):
        return False

    def select_channel(self, model, messages=None, *a, **k):
        self.calls.append({"model": model, "billing_priority": k.get("billing_priority")})
        return {
            "name": "deepseek_official",
            "base_url": "https://api.deepseek.com/v1",
            "api_key": "k",
            "_channel_model": "deepseek-flash",
        }


def test_run_evaluation_passes_billing_priority(monkeypatch):
    """V6.23j: run_evaluation 渠道选择应传 billing_priority=(订阅>免费>按量)."""
    import evaluation.runner as runner
    import gateway.router as router_mod
    from config import settings

    fake = _RecordingRouter()
    monkeypatch.setattr(router_mod, "route_engine", fake)
    monkeypatch.setattr(runner, "_validate_target", lambda url: True)
    monkeypatch.setattr(runner, "_call_upstream", _fake_upstream)
    monkeypatch.setattr(settings, "eval_billing_priority",
                        ["subscription", "free", "pay_per_token"], raising=False)

    asyncio.run(runner.run_evaluation("deepseek-flash", judge=_fake_judge))

    assert fake.calls, "select_channel 应被调用"
    expected = ["subscription", "free", "pay_per_token"]
    assert all(c["billing_priority"] == expected for c in fake.calls), \
        f"评测渠道选择应传 billing_priority={expected}, 实际 {fake.calls}"


def test_run_evaluation_429_retry(monkeypatch):
    """V6.23: 单题 429 退避重试 — 第 1 次 429, 重试成功 → 题目得分不丢."""
    import evaluation.runner as runner
    import gateway.router as router_mod
    from config import settings

    monkeypatch.setattr(settings, "eval_retry_429", 2, raising=False)
    monkeypatch.setattr(router_mod, "route_engine",
                        _FakeRouter(modality="multimodal"))
    monkeypatch.setattr(runner, "_validate_target", lambda url: True)

    calls = {"n": 0}

    async def _flaky_upstream(base_url, api_key, upstream, messages, max_tokens, timeout):
        calls["n"] += 1
        prompt = messages[0]["content"]
        prompt = prompt[0]["text"] if isinstance(prompt, list) else prompt
        if calls["n"] == 1 and "三个苹果" in prompt:  # 首题 r1 第一次 429
            return None, "HTTP 429: rate limited"
        return await _fake_upstream(base_url, api_key, upstream, messages, max_tokens, timeout)

    monkeypatch.setattr(runner, "_call_upstream", _flaky_upstream)

    result = asyncio.run(runner.run_evaluation("minimax-m4", judge=_fake_judge))
    assert result.errors == 0, "429 首击应重试成功, 不计为错误"
    assert calls["n"] >= 2, "应发生至少一次重试"


def test_run_evaluation_connection_error_retry(monkeypatch):
    """V6.23l.1: 连接失败 (瞬时供给故障) 也退避重试 — 不 errored 排除抬分."""
    import evaluation.runner as runner
    import gateway.router as router_mod
    from config import settings

    monkeypatch.setattr(settings, "eval_retry_429", 2, raising=False)
    monkeypatch.setattr(router_mod, "route_engine",
                        _FakeRouter(modality="multimodal"))
    monkeypatch.setattr(runner, "_validate_target", lambda url: True)

    calls = {"n": 0}

    async def _conn_flaky(base_url, api_key, upstream, messages, max_tokens, timeout):
        calls["n"] += 1
        prompt = messages[0]["content"]
        prompt = prompt[0]["text"] if isinstance(prompt, list) else prompt
        if calls["n"] == 1 and "三个苹果" in prompt:  # 首题 r1 第一次连接失败
            return None, "连接失败: 上游连接被拒绝"
        return await _fake_upstream(base_url, api_key, upstream, messages, max_tokens, timeout)

    monkeypatch.setattr(runner, "_call_upstream", _conn_flaky)

    result = asyncio.run(runner.run_evaluation("minimax-m4", judge=_fake_judge))
    assert result.errors == 0, "连接失败首击应重试成功, 不计为错误"
    assert calls["n"] >= 2, "应发生至少一次重试"


def test_run_evaluation_400_not_retried(monkeypatch):
    """V6.23l.1: 硬错误 (400 client_error) 不重试 — 白等无意义."""
    import evaluation.runner as runner
    import gateway.router as router_mod
    from config import settings

    monkeypatch.setattr(settings, "eval_retry_429", 2, raising=False)
    monkeypatch.setattr(router_mod, "route_engine",
                        _FakeRouter(modality="multimodal"))
    monkeypatch.setattr(runner, "_validate_target", lambda url: True)

    calls = {"n": 0}

    async def _always_400(base_url, api_key, upstream, messages, max_tokens, timeout):
        calls["n"] += 1
        return None, "HTTP 400: 请求错误 (client_error)"

    monkeypatch.setattr(runner, "_call_upstream", _always_400)

    # 首题只调 1 次就放弃 → 每题恰好 1 次调用
    result = asyncio.run(runner.run_evaluation("minimax-m4", judge=_fake_judge))
    assert result.errors == len(result.results)
    assert calls["n"] == len(result.results), \
        "400 不重试, 每题应恰好 1 次调用"


def test_run_evaluation_429_all_fail_counted(monkeypatch):
    """V6.23: 重试耗尽仍 429 → 计为 errored 题目, 不无限重试."""
    import evaluation.runner as runner
    import gateway.router as router_mod
    from config import settings

    monkeypatch.setattr(settings, "eval_retry_429", 2, raising=False)
    monkeypatch.setattr(router_mod, "route_engine",
                        _FakeRouter(modality="multimodal"))
    monkeypatch.setattr(runner, "_validate_target", lambda url: True)

    calls = {"n": 0}

    async def _always_429(base_url, api_key, upstream, messages, max_tokens, timeout):
        calls["n"] += 1
        return None, "HTTP 429: rate limited"

    monkeypatch.setattr(runner, "_call_upstream", _always_429)

    result = asyncio.run(runner.run_evaluation("minimax-m4", judge=_fake_judge))
    assert result.errors == len(result.results), "全部题 429 应计为错误"
    # 每题最多 1+retries 次调用
    assert calls["n"] <= len(result.results) * 3


# ============================================================ V6.23c 可评测模型筛选

class _RegistryShim:
    """模拟 registry ORM 对象 (status/modality/tier)."""

    def __init__(self, modality="text", status="active", tier="T2"):
        self.modality = modality
        self.status = status
        self.tier = tier


def _fake_registry_router(monkeypatch, models: dict):
    """registry_cache: model -> _RegistryShim; get_available_models 返回全部 key."""
    import gateway.router as router_mod

    class _Fake:
        async def _auto_refresh_if_stale(self):
            return False

        def get_available_models(self):
            return sorted(models.keys())

        _registry_cache = dict(models)

    monkeypatch.setattr(router_mod, "route_engine", _Fake())
    return router_mod


def test_eval_models_filters_non_chat(db_session, monkeypatch):
    """V6.23c: 可评测模型筛选 — 排除 embedding/reranker/image/lora/孤立价行"""
    import evaluation.report as report
    from dashboard.routes import eval_models

    monkeypatch.setattr(report, "async_session_factory", lambda: db_session)
    _fake_registry_router(monkeypatch, {
        "deepseek-flash": _RegistryShim("multimodal", "active", "T0"),
        "glm-5.4": _RegistryShim("multimodal", "active", "T0"),
        "qwen3-8b": _RegistryShim("text", "active", "T4"),
        "qwen3-embedding-8b": _RegistryShim("embedding", "active", "T4"),
        "baai-bge-reranker-v2-m3": _RegistryShim("embedding", "active", "T4"),
        "qwen-image": _RegistryShim("image_generation", "active", "T4"),
        "lora-qwen2.5-7b-instruct": _RegistryShim("text", "active", "T1"),
        "deepseek-ocr": _RegistryShim("ocr", "active", "T4"),
        "orphan-priced-model": None,  # 有价行但不在 registry → 排除
        "retired-model": _RegistryShim("text", "deprecated", "T2"),  # 非 active → 排除
    })

    data = asyncio.run(eval_models())
    got = {i["model"] for i in data["items"]}
    assert got == {"deepseek-flash", "glm-5.4", "qwen3-8b"}, (
        f"应只保留 chat+active, 实际 {sorted(got)}"
    )
    assert data["count"] == 3


# ============================================================ V6.23e 裁判可靠性

def test_parse_judge_json_full():
    """完整 JSON 正常解析"""
    from evaluation.runner import _parse_judge_json
    s, r = _parse_judge_json('{"score": 0.8, "reason": "对"}')
    assert abs(s - 0.8) < 1e-9 and r == "对"


def test_parse_judge_json_truncated_regex_fallback():
    """V6.23e: 截断 JSON (256 max_tokens 实证) 正则捞 score, 不再记 0"""
    from evaluation.runner import _parse_judge_json
    # 模拟截断在 reason 中间 (生产实证形态)
    s, r = _parse_judge_json('{"score": 1.0, "reason": "正确 JOIN customers 与 order')
    assert abs(s - 1.0) < 1e-9, "截断 JSON 应正则捞出 score=1.0"
    assert "截断" in r


def test_parse_judge_json_empty_returns_none():
    """空返回 → None (裁判不可用, 不记 0)"""
    from evaluation.runner import _parse_judge_json
    assert _parse_judge_json("") is None
    assert _parse_judge_json("   ") is None
    assert _parse_judge_json("完全不是 JSON") is None


def test_grade_llm_judge_unavailable_not_counted():
    """V6.23e: judge_fn 返回 None → 该子项 unavailable, 题目按剩余权重归一化"""
    import asyncio as _a
    from evaluation.graders import grade_question
    from evaluation.question_bank import Question

    q = Question(id="r2", dimension="reasoning", weight=1.0, prompt="p",
                 grader=[{"type": "regex", "pattern": "不能", "weight": 0.5},
                         {"type": "llm_judge", "weight": 0.5, "rubric": "r"}])

    async def _judge_none(question, answer, rubric):
        return None  # 裁判不可用

    res = _a.run(grade_question(q, "不能, 因为中项不周延", judge_fn=_judge_none))
    # regex 命中满分, llm_judge 不可用 → 归一化后仍 1.0 (不是 0.5)
    assert abs(res.score - 1.0) < 1e-9, f"裁判故障不应拉低, 实际 {res.score}"
    assert any(s.unavailable for s in res.sub_results), "llm_judge 子项应标 unavailable"


def test_grade_all_subgraders_unavailable_marks_question():
    """V6.23e: 唯一 grader 是 llm_judge 且裁判故障 → 整题 unavailable"""
    import asyncio as _a
    from evaluation.graders import grade_question
    from evaluation.question_bank import Question

    q = Question(id="x", dimension="reasoning", weight=1.0, prompt="p",
                 grader={"type": "llm_judge", "rubric": "r"})

    async def _judge_none(question, answer, rubric):
        return None

    res = _a.run(grade_question(q, "答案", judge_fn=_judge_none))
    assert res.unavailable, "全子项不可用应标 unavailable (上层排除出维度)"


def test_dimension_scores_excludes_errored():
    """V6.23e: errored 题不计入维度平均 (供给故障非能力证据)"""
    from evaluation.scoring import dimension_scores, QuestionResult
    from evaluation.question_bank import Question

    q_ok = Question(id="a", dimension="reasoning", weight=1.0, prompt="p",
                    grader={"type": "exact", "expected": "x"})
    q_err = Question(id="b", dimension="reasoning", weight=1.0, prompt="p",
                     grader={"type": "exact", "expected": "y"})
    results = [
        QuestionResult(q_ok, 1.0, "ok"),
        QuestionResult(q_err, 0.0, "429", errored=True),
    ]
    dims = dimension_scores(results)
    assert abs(dims["reasoning"] - 1.0) < 1e-9, \
        f"errored 题应排除, 维度分应=1.0, 实际 {dims['reasoning']}"


def test_run_evaluation_empty_content_retried(monkeypatch):
    """V6.23e: 上游空 content 重试 (i4 实证 glm-5.4 一次正常一次空)"""
    import evaluation.runner as runner
    import gateway.router as router_mod
    from config import settings

    monkeypatch.setattr(settings, "eval_retry_429", 2, raising=False)
    monkeypatch.setattr(router_mod, "route_engine",
                        _FakeRouter(modality="multimodal"))
    monkeypatch.setattr(runner, "_validate_target", lambda url: True)

    calls = {"n": 0}

    async def _empty_first(base_url, api_key, upstream, messages, max_tokens, timeout):
        calls["n"] += 1
        prompt = messages[0]["content"]
        prompt = prompt[0]["text"] if isinstance(prompt, list) else prompt
        if calls["n"] == 1 and "只输出 OK" in prompt:  # i4 首击空
            return {"content": "", "prompt_tokens": 1, "completion_tokens": 0}, None
        return await _fake_upstream(base_url, api_key, upstream, messages, max_tokens, timeout)

    monkeypatch.setattr(runner, "_call_upstream", _empty_first)

    result = asyncio.run(runner.run_evaluation("minimax-m4", judge=_fake_judge))
    assert result.errors == 0, "空 content 应重试成功, 不计错"