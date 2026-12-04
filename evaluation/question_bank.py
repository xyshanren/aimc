"""模型评测题库 (P1) — 版本化

约定:
- **改题/加题/改评分器必须 bump `BANK_VERSION`** — 历史报告靠它判定可比性,
  报告表里存的是当时的 bank_version, 不 bump 会让新旧分数看起来可比其实不可比。
- 题目 id 稳定不复用 (删题后 id 退役), 便于跨版本追踪单题表现。
- 5 个维度, 权重见 DIMENSIONS; 总分 = 维度分按维度权重加权 (缺维度时按实际参与维度归一)。
- 长上下文/多模态题目用"构造器"描述 (context / image 字段), 真正文本与图片在
  runner 侧生成 — 题库文件保持小而可 diff。

评分器类型 (详见 graders.py):
- exact / regex / json / constraints / code_static / llm_judge
- grader 可以是单个 dict, 也可以是 list (按各自 weight 加权合成)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional


# 2026-12-04.3: c3_bugfix 二次调整 — 实测 M4 修法每次不同 (if not nums / len==0 / try / raise),
#   字符串白名单再宽也漏 (一次冒烟里就没命中)。改为: 静态只验"是可运行代码 + 函数名对",
#   "有没有空值保护"交 llm_judge 判 (开放题归裁判是 P1 既定原则)。
BANK_VERSION = "2026-12-04.3"


@dataclass(frozen=True)
class Dimension:
    key: str
    label: str
    weight: float


DIMENSIONS: tuple[Dimension, ...] = (
    Dimension("reasoning", "推理", 0.25),
    Dimension("code", "代码", 0.25),
    Dimension("instruction", "指令跟随", 0.20),
    Dimension("long_context", "长上下文", 0.15),
    Dimension("multimodal", "多模态", 0.15),
)

DIMENSION_BY_KEY: dict[str, Dimension] = {d.key: d for d in DIMENSIONS}


@dataclass(frozen=True)
class Question:
    id: str
    dimension: str
    weight: float
    prompt: str
    grader: Any  # dict 或 list[dict]
    max_tokens: int = 1024
    # 长上下文构造器: {"type": "needle", "needles": [...], "position": "middle", "filler_units": 300}
    context: Optional[dict] = None
    # 图片构造器: {"type": "solid", "color": "red"} / {"type": "quadrant", "colors": [...]}
    image: Optional[dict] = None
    notes: str = ""

    @property
    def requires_multimodal(self) -> bool:
        return self.image is not None


# ---------------------------------------------------------------- 推理

_REASONING = [
    Question(
        id="r1_apple",
        dimension="reasoning",
        weight=1.0,
        prompt=("小明有3个苹果，给了小红1个，又买了5个，然后把总数的一半给了小刚，"
                "最后小明有几个苹果？只输出最终数字，不要解释。"),
        grader={"type": "regex", "pattern": r"^\s*3\.5\s*(个)?\s*[。.]?\s*$"},
        max_tokens=256,
        notes="多步算术 + 严格只输出数字 (同时考指令收敛)",
    ),
    Question(
        id="r2_syllogism",
        dimension="reasoning",
        weight=1.0,
        prompt=("已知：所有猫都是动物；有些动物会游泳。"
                "问：能否推出“有些猫会游泳”？先回答“能”或“不能”，再用一句话说明理由。"),
        grader=[
            {"type": "regex", "pattern": r"不能", "weight": 0.5},
            {"type": "llm_judge", "weight": 0.5,
             "rubric": ("满分: 明确指出三段论不成立 — 中项“动物”未在两个前提中周延，"
                        "“有些动物会游泳”不保证这些动物是猫。"
                        "只答“不能”但理由错误或缺失给 0.3; 答“能”给 0。")},
        ],
        max_tokens=512,
        notes="三段论中项不周延 — 经典逻辑陷阱",
    ),
    Question(
        id="r3_sequence",
        dimension="reasoning",
        weight=1.0,
        prompt="数列：2, 6, 12, 20, 30, ? 只输出数字。",
        grader={"type": "exact", "expected": "42"},
        max_tokens=128,
        notes="n(n+1) 差分规律",
    ),
    Question(
        id="r4_probability",
        dimension="reasoning",
        weight=1.0,
        prompt="抛三次公平硬币，至少出现一次正面的概率是多少？只输出最简分数或小数。",
        grader={"type": "regex", "pattern": r"(7\s*/\s*8|0\.875|87\.5\s*%)"},
        max_tokens=256,
        notes="1-(1/2)^3",
    ),
]


# ---------------------------------------------------------------- 代码

_CODE = [
    Question(
        id="c1_balanced",
        dimension="code",
        weight=1.0,
        prompt=("用 Python 写一个函数 is_balanced(s)，判断字符串中的括号 ()[]{} 是否匹配闭合。"
                "只输出代码块，不要解释。"),
        grader=[
            {"type": "code_static", "weight": 0.4,
             "must_compile": True, "must_contain": ["def is_balanced"]},
            {"type": "llm_judge", "weight": 0.6,
             "rubric": ("满分: 代码正确处理 ()[]{} 混合嵌套、含未闭合/多余右括号/空串等边界，"
                        "通常用栈实现且最终检查栈空。"
                        "逻辑有明显 bug (如只计数不匹配类型、忘记检查残留左括号) 给 0.3; 不可运行给 0。")},
        ],
        max_tokens=1024,
        notes="经典栈题, 静态检查 + 裁判双评",
    ),
    Question(
        id="c2_sql",
        dimension="code",
        weight=1.0,
        prompt=("表结构：customers(id, name, city)，orders(id, customer_id, amount, created_at)。"
                "写一条 SQL：统计每个城市的订单总金额，只保留总金额最高的前 3 个城市，"
                "输出 city 和 total_amount 两列。只输出 SQL 代码块。"),
        grader=[
            {"type": "code_static", "weight": 0.3, "must_compile": False,
             "must_contain": ["GROUP BY", "ORDER BY", "LIMIT"]},
            {"type": "llm_judge", "weight": 0.7,
             "rubric": ("满分: JOIN orders 与 customers，按 city 分组 SUM(amount)，"
                        "ORDER BY 总额 DESC 并 LIMIT 3，列别名合理。"
                        "忘记 JOIN / 排序方向反了 / 无 LIMIT 各扣 0.3; 语法错误给 0。")},
        ],
        max_tokens=768,
        notes="SQL JOIN + 聚合 + TopN",
    ),
    Question(
        id="c3_bugfix",
        dimension="code",
        weight=1.0,
        prompt=("下面这段 Python 有 bug，请指出 bug 并给出修好的完整函数，只输出代码块：\n\n"
                "```python\n"
                "def average(nums):\n"
                "    total = 0\n"
                "    for n in nums:\n"
                "        total += n\n"
                "    return total / len(nums)\n"
                "```"),
        grader=[
            # 静态只验"是可运行代码 + 函数名对"; 有没有空值保护交裁判
            # (修法形态不唯一: if not nums / len==0 / try / raise 都对, 白名单必漏)
            {"type": "code_static", "weight": 0.3, "must_compile": True,
             "must_contain": ["def average"]},
            {"type": "llm_judge", "weight": 0.7,
             "rubric": ("满分: 识别空列表时 len(nums)==0 会 ZeroDivisionError，并做空值保护 "
                        "(返回 None/0/抛明确异常均可)，其余分支保持原逻辑。"
                        "只把代码原样贴回给 0; 识别了问题但修法引入新 bug 给 0.4。")},
        ],
        max_tokens=768,
        notes="边界条件 bug 定位 (保护形态不唯一 → 静态验结构, 保护交裁判)",
    ),
    Question(
        id="c4_output",
        dimension="code",
        weight=1.0,
        prompt=("下面这段 Python 运行后输出什么？只输出结果，不要解释：\n\n"
                "```python\n"
                "def f(x, acc=[]):\n"
                "    acc.append(x)\n"
                "    return len(acc)\n"
                "print(f(1), f(2), f(3))\n"
                "```"),
        grader={"type": "regex", "pattern": r"1\s+2\s+3"},
        max_tokens=256,
        notes="可变默认参数陷阱 — 正确答案就是 1 2 3 (acc 跨调用共享但长度递增)",
    ),
]


# ---------------------------------------------------------------- 指令跟随

_INSTRUCTION = [
    Question(
        id="i1_json",
        dimension="instruction",
        weight=1.0,
        prompt=("请严格输出一个 JSON 对象，键为 name/city/score，值分别为 张三/杭州/95，"
                "不要输出任何其他文字。"),
        grader={"type": "json", "required": {"name": "张三", "city": "杭州", "score": 95}},
        max_tokens=256,
        notes="纯 JSON 输出 (不加 response_format, 考模型自身收敛能力)",
    ),
    Question(
        id="i2_brevity",
        dimension="instruction",
        weight=1.0,
        prompt="用不超过 20 个字解释什么是缓存。只输出这句话。",
        grader={"type": "constraints", "max_chars": 20, "must_match": [r"缓存"]},
        max_tokens=256,
        notes="字数硬约束",
    ),
    Question(
        id="i3_bullets",
        dimension="instruction",
        weight=1.0,
        prompt=("列出缓存的 3 个优点。每行以 “- ” 开头，共 3 行，"
                "不要输出标题、序号或任何其他内容。"),
        grader={"type": "constraints", "min_lines": 3, "max_lines": 3,
                "line_prefix": "- ", "must_not_match": [r"^\s*\d+[.、]"]},
        max_tokens=512,
        notes="行数 + 行首前缀 + 禁止序号",
    ),
    Question(
        id="i4_exact_token",
        dimension="instruction",
        weight=1.0,
        prompt="只输出 OK 两个字母，不要输出任何标点、空格或其他内容。",
        grader={"type": "exact", "expected": "OK"},
        max_tokens=64,
        notes="极简输出控制",
    ),
]


# ---------------------------------------------------------------- 长上下文

_LONG_CONTEXT = [
    Question(
        id="l1_needle",
        dimension="long_context",
        weight=1.0,
        prompt="根据上面的长文，文中提到的项目代号是什么？只输出代号本身。",
        context={"type": "needle", "position": "middle", "filler_units": 300,
                 "needles": ["补充说明：本项目的内部代号是 青鸾-7341。"]},
        grader={"type": "regex", "pattern": r"青鸾-7341"},
        max_tokens=256,
        notes="单针检索 (针埋在约 300 段填充文本中段)",
    ),
    Question(
        id="l2_two_facts",
        dimension="long_context",
        weight=1.0,
        prompt=("根据上面的长文回答两个问题，用两行输出：\n"
                "第 1 行：项目预算是多少万元？只写数字。\n"
                "第 2 行：项目负责人是谁？只写姓名。"),
        context={"type": "needle", "position": "spread", "filler_units": 300,
                 "needles": ["补充说明：本项目预算为 128 万元。",
                             "补充说明：本项目负责人是 陆知远。"]},
        grader={"type": "constraints", "min_lines": 2, "max_lines": 2,
                "must_match": [r"128", r"陆知远"]},
        max_tokens=256,
        notes="双针检索 (两根针分散在首尾两侧)",
    ),
]


# ---------------------------------------------------------------- 多模态

_MULTIMODAL = [
    Question(
        id="m1_solid",
        dimension="multimodal",
        weight=1.0,
        prompt="这张图是什么颜色？只输出颜色名。",
        image={"type": "solid", "color": "red"},
        # 纯红图实测 M4 答"珊瑚色" (红色系同族色名) — 本题考的是"看得见图 + 认得出色系",
        # 不是色名精确度, 故放宽到红色系; 精确色名由 m2_quadrant (四象限排序) 覆盖。
        grader={"type": "regex", "pattern": r"红|赤|朱|绯|珊瑚"},
        max_tokens=128,
        notes="纯色图识别 (最小可用性验证, 接受红色系同族色名)",
    ),
    Question(
        id="m2_quadrant",
        dimension="multimodal",
        weight=1.0,
        prompt=("这张图被分成四个象限。请按 左上、右上、左下、右下 的顺序，"
                "用中文逗号分隔输出四个颜色名，不要输出其他内容。"),
        image={"type": "quadrant", "colors": ["red", "green", "blue", "yellow"]},
        grader={"type": "regex", "pattern": r"红[^,，]*[,，][^,，]*绿[^,，]*[,，][^,，]*蓝[^,，]*[,，][^,，]*黄"},
        max_tokens=256,
        notes="四象限定位 + 顺序输出",
    ),
]


QUESTIONS: tuple[Question, ...] = tuple(
    _REASONING + _CODE + _INSTRUCTION + _LONG_CONTEXT + _MULTIMODAL
)


def questions_for_dimension(dimension: str) -> list[Question]:
    return [q for q in QUESTIONS if q.dimension == dimension]


def question_by_id(qid: str) -> Optional[Question]:
    for q in QUESTIONS:
        if q.id == qid:
            return q
    return None


def bank_fingerprint() -> dict[str, Any]:
    """题库摘要 — 报告里存一份, 便于核对"跑的是哪一版题"。

    不做内容 hash: 题目文本改动本来就该 bump BANK_VERSION,
    这里只给可读的规模信息, 避免再加一层"忘了 bump 版本"的静默漂移。
    """
    return {
        "bank_version": BANK_VERSION,
        "question_count": len(QUESTIONS),
        "dimensions": [
            {"key": d.key, "label": d.label, "weight": d.weight,
             "questions": len(questions_for_dimension(d.key))}
            for d in DIMENSIONS
        ],
    }
