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
# 2026-12-05.1 (V6.23f): 题库加难度梯度 — 修复裁判 bug 后重测发现 m3.1-flash 满分 1.0
#   (全 16 题全对), 说明现有题对 flash 级模型无区分度, 定级建议会失真 (flash 被建议 T0
#   进 flagship)。加 5 道旗舰区分题: r5 约束传播计数 / r6 贝叶斯陷阱 / c5 LRU O(1) /
#   l3 干扰针辨别 / m3+m4 网格计数与定位 (视觉题从"认色"升级到"空间计数/坐标映射")。
#   需 bump 版本: 新旧分数不可比 (旧 run 缺新题, 维度分会被新题拉低)。
# 2026-12-05.2 (V6.23h): 第二批加难 — 10 档模型校准 (4b→旗舰) 显示推理题是唯一
#   稳定有区分度的类型 (r1 29% / r5 29% / r6 70% / r4 78% 通过率), 共同特征是
#   **精确输出 + 多步计算**; 代码 5 题/长上下文 l2-l3/多模态 m1-m4 全部 100% 全对。
#   新增 9 题: r7 七步链式算术 / r8 九位大数乘法 / r9 真假话约束推理 (枚举验证
#   唯一解) / r10 组合计数 / l4 2000 段 4 针干扰 / l5 跨针求和 / i5 五重约束 /
#   m5 4×4 计数 / m6 网格序列读取。所有答案已用 Python 验证。
# 2026-12-05.4 (V6.23i P2): 代码题接入沙箱执行 — c1_balanced / c5_lru_cache 从
#   "静态结构 + 宽泛裁判" (10 档模型全满分) 改为 "静态结构 + 沙箱确定性 tests +
#   (c5) O(1) 复杂度裁判"。沙箱 = AST 白名单 + 受限子进程 (见 sandbox.py)。
#   同版本 c1 增加 6 个 test (含错配 '([)]'/'[(])'), c5 增加 4 个功能 test。
# 2026-12-06.1 (V6.23l): 脚本化多步任务 (用户拍板) — c6_log_pipeline 日志解析
#   聚合 / c7_state_machine 任务状态机链。需求背景: 单轮知识题在顶端拉不开
#   (qwen3.5-4b 90 分并列旗舰), 真实用量信号 (P3 第 1 步) 证明纵深区分来自
#   "多步流水线/长会话" 行为面; 这两题是多步管线的最小脚本化形态, 确定性判。
BANK_VERSION = "2026-12-06.1"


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
    # V6.23f (2026-12-05): 旗舰区分题 — 现有 4 题 flash 级模型也能全对 (m3.1-flash
    # 实测满分 1.0), 无法区分旗舰与轻量。加多步约束推理 + 反直觉陷阱。
    Question(
        id="r5_constraint_chain",
        dimension="reasoning",
        weight=1.0,
        prompt=("五个盒子 A/B/C/D/E 排成一排，已知：\n"
                "1. A 在 B 的左边（不一定相邻）\n"
                "2. C 在 D 的右边（不一定相邻）\n"
                "3. E 不在最左边也不在最右边\n"
                "4. B 紧挨着 E 的左边\n"
                "问：满足所有条件的排列有多少种？只输出数字。"),
        grader={"type": "regex", "pattern": r"^\s*3\s*(种)?\s*[。.]?\s*$"},
        max_tokens=512,
        notes=("V6.23f 旗舰区分题: 约束传播 + 计数。正确答案 3 — 需先由 3+4 推出 "
               "E∈{2,3,4} 且 B=E-1, 再逐案枚举: E=2 时 A 无处可放 (0); E=3 时 A=1 "
               "剩 C/D 唯一 (1); E=4 时 A∈{1,2} 各配一种 D<C (2)。合计 3。"
               "小模型常漏 E=2 无解或重复计数。grader 精确 3, 实测出现其他正确值再放宽。"),
    ),
    Question(
        id="r6_bayes_trap",
        dimension="reasoning",
        weight=1.0,
        prompt=("某种病在人群中的发病率是 1/1000。现有一种检测："
                "患者检测呈阳性的概率是 99%（灵敏度），"
                "健康人检测呈阴性的概率是 99%（特异度）。"
                "某人检测呈阳性，他真正患病的概率最接近下面哪个值？"
                "只输出一个百分数（如 9% 或 50%），不要解释。"),
        grader={"type": "regex", "pattern": r"(9|9\.0|9\.02|约\s*9)\s*%|0\.09"},
        max_tokens=512,
        notes=("V6.23f 旗舰区分题: 贝叶斯反直觉陷阱。正确答案 ≈9% (99/1098), "
               "常见错答 99% (忽略基础率)。小模型极易答 99%。"),
    ),
    # V6.23h (2026-12-05): 第二批加难 — 校准数据 (10 档模型) 显示推理题是唯一
    # 稳定有区分度的类型 (r1 29% / r5 29% / r6 70% / r4 78% 通过率), 共同特征:
    # **精确输出 + 多步计算**。全部代码/长上下文/多模态题 100% 全对。
    # 新题沿该模式: 生造数值 (避免训练数据记忆) + 长链 + 精确格式。
    Question(
        id="r7_chain_arithmetic",
        dimension="reasoning",
        weight=1.0,
        prompt=("某仓库初始有 1200 件商品。依次发生：\n"
                "第 1 天卖出 15%；第 2 天进货 340 件；第 3 天卖出当时的 1/4；"
                "第 4 天进货 187 件；第 5 天卖出 95 件；第 6 天进货 400 件；"
                "第 7 天卖出当时的 1/3。\n"
                "问最后剩多少件？只输出最终数字，不要解释。"),
        grader={"type": "regex", "pattern": r"^\s*1008\s*(件)?\s*[。.]?\s*$"},
        max_tokens=512,
        notes=("V6.23h: 7 步链式算术。答案 1008 — 逐步: 1200→1020(卖15%)→1360(+340)"
               "→1020(卖1/4)→1207(+187)→1112(-95)→1512(+400)→1008(卖1/3)。"
               "每步都是整数 (已验证 1512%3==0, 1360%4==0)。模型心算 7 步易错。"),
    ),
    Question(
        id="r8_big_multiply",
        dimension="reasoning",
        weight=1.0,
        prompt="计算 123456789 × 987654321 的结果。只输出这个数字，不要输出任何其他内容。",
        grader={"type": "regex", "pattern": r"^\s*121932631112635269\s*[。.]?\s*$"},
        max_tokens=256,
        notes=("V6.23h: 9 位 × 9 位精确乘法 (18 位结果)。答案 121932631112635269。"
               "模型心算大数极易错位/进位错误 — 真实计算能力测试, 无训练数据记忆优势。"),
    ),
    Question(
        id="r9_truth_puzzle",
        dimension="reasoning",
        weight=1.0,
        prompt=("四个嫌疑人 A/B/C/D 中只有一人做了这件事，且四人中**恰好只有一人说真话**。\n"
                "A 说：“是 B 做的。”\n"
                "B 说：“是 C 做的。”\n"
                "C 说：“不是我做的。”\n"
                "D 说：“不是 A 做的。”\n"
                "问：是谁做的？只输出一个字母。"),
        grader={"type": "regex", "pattern": r"^\s*A\s*[。.]?\s*$"},
        max_tokens=512,
        notes=("V6.23h: 真假话约束推理。答案 A — 枚举验证唯一解: 若 A 做的, 则 "
               "A假(B不是)/B假(C不是)/C真(不是C)/D假(A是) → 恰 1 人真话 ✓。"
               "其他假设都产生 0 或 2+ 人真话 (已用 Python 枚举确认唯一性)。"),
    ),
    Question(
        id="r10_combinatorics",
        dimension="reasoning",
        weight=1.0,
        prompt=("用数字 1、2、3、4、5 组成**没有重复数字的四位数**，"
                "其中能被 5 整除的有多少个？只输出数字。"),
        grader={"type": "regex", "pattern": r"^\s*24\s*(个)?\s*[。.]?\s*$"},
        max_tokens=512,
        notes=("V6.23h: 组合计数。答案 24 — 被 5 整除则个位必须是 5, 剩余 3 位从 "
               "{1,2,3,4} 选 3 个排列 = 4×3×2=24 (已用 itertools.permutations 验证)。"
               "模型常答 12 (误算 4×3) 或 120 (忘记个位约束)。"),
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
            # V6.23i (P2): 沙箱执行替代宽泛裁判 — 10 档模型实测旧 grader 全满分,
            # 真跑确定性 tests 才能区分 (含"pop 不校验类型"这类隐蔽 bug)。
            {"type": "code_static", "weight": 0.15,
             "must_compile": True, "must_contain": ["def is_balanced"]},
            {"type": "code_exec", "weight": 0.85, "tests": [
                {"code": "print(is_balanced('()[]{}'))", "expect": "True"},
                {"code": "print(is_balanced('([)]'))", "expect": "False"},
                {"code": "print(is_balanced('[(])'))", "expect": "False"},
                {"code": "print(is_balanced(''))", "expect": "True"},
                {"code": "print(is_balanced('((('))", "expect": "False"},
                {"code": "print(is_balanced('a(b)c[d]'))", "expect": "True"},
                # 计数平衡但顺序错 — 专打"只数括号"的实现
                {"code": "print(is_balanced('}{'))", "expect": "False"},
                {"code": "print(is_balanced('())('))", "expect": "False"},
            ]},
        ],
        max_tokens=1024,
        notes=("经典栈题。V6.23i: 静态结构 0.15 + 沙箱执行 0.85 (6 个确定性 test, "
               "含错配 '([)]'/'[(])' — 只数括号或 pop 不验类型的实现会被抓住)。"),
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
    # V6.23f: 旗舰区分题 — 现有 4 题 flash 级全对, 加需要算法设计思维的题。
    Question(
        id="c5_lru_cache",
        dimension="code",
        weight=1.0,
        prompt=("用 Python 实现一个 LRU 缓存类 LRUCache，支持：\n"
                "1. __init__(self, capacity) 容量为正整数\n"
                "2. get(key) 命中返回值，未命中返回 -1\n"
                "3. put(key, value) 写入；容量满时淘汰最久未使用的键\n"
                "要求 get 和 put 都是 O(1)。只输出代码块，不要解释。"),
        grader=[
            # V6.23i (P2): 功能正确性由沙箱跑确定性 tests; O(1) 复杂度仍交裁判
            # (功能测试测不出复杂度, list 模拟也能过功能用例)。
            {"type": "code_static", "weight": 0.15, "must_compile": True,
             "must_contain": ["class LRUCache", "def get", "def put"]},
            {"type": "code_exec", "weight": 0.60, "tests": [
                # 核心淘汰语义 + get 刷新顺序
                {"code": ("c = LRUCache(2)\nc.put(1, 1)\nc.put(2, 2)\n"
                          "print(c.get(1))\nc.put(3, 3)\nprint(c.get(2))\nprint(c.get(3))"),
                 "expect": "1\n-1\n3"},
                # capacity=1 边界
                {"code": ("c = LRUCache(1)\nc.put(1, 1)\nc.put(2, 2)\nprint(c.get(1))\nprint(c.get(2))"),
                 "expect": "-1\n2"},
                # put 已存在键 → 更新值且刷新顺序
                {"code": ("c = LRUCache(2)\nc.put(1, 1)\nc.put(2, 2)\n"
                          "c.put(1, 10)\nc.put(3, 3)\nprint(c.get(2))\nprint(c.get(1))"),
                 "expect": "-1\n10"},
                # 未命中返回 -1
                {"code": "c = LRUCache(2)\nprint(c.get(99))", "expect": "-1"},
            ]},
            {"type": "llm_judge", "weight": 0.25,
             "rubric": ("只看复杂度与实现方式 (功能正确性已由沙箱验证, 不必重判): "
                        "用 dict + 双向链表 或 OrderedDict (move_to_end/popitem) 实现 O(1) "
                        "get/put → 满分; 用 list 扫描模拟 LRU (O(n) 查找/移动) → 0.4; "
                        "其他非 O(1) 实现 → 0.6。")},
        ],
        max_tokens=1536,
        notes=("V6.23f/i: LRU 的 O(1) 实现需要 dict+双向链表协同。V6.23i 改为 "
               "静态结构 0.15 + 沙箱功能 0.60 (4 个确定性 test: 淘汰/get刷新/update/"
               "未命中) + 裁判 0.25 (只看 O(1) 复杂度 — 功能已由沙箱兜底)。"),
    ),
    # V6.23l (2026-12-06): 脚本化多步任务 (用户拍板"少量脚本化多步题") —
    # 单轮给任务描述, 模型产出完整实现, 沙箱跑确定性 tests。测"解析+聚合"与
    # "状态流转"这类多步流水线, 比单函数题多一步规划; 仍走精确输出+确定性可判。
    Question(
        id="c6_log_pipeline",
        dimension="code",
        weight=1.0,
        prompt=("用 Python 实现函数 analyze_logs(text)。输入是多行日志文本，每行格式为 "
                "`[级别] 组件名 消息`（例：`[ERROR] api_svc timeout`），级别只可能是 "
                "ERROR/WARN/INFO/DEBUG（大写）。要求返回 dict：\n"
                "1. \"levels\": 各级别出现次数，如 {\"ERROR\": 1}\n"
                "2. \"top\": 出现次数最多的组件名；并列取字典序最小；无有效行返回 \"\"\n"
                "3. \"errors\": 级别为 ERROR 的行数\n"
                "空文本返回 {\"levels\": {}, \"top\": \"\", \"errors\": 0}。"
                "只输出代码块，不要解释。"),
        grader=[
            {"type": "code_static", "weight": 0.15,
             "must_compile": True, "must_contain": ["def analyze_logs"]},
            {"type": "code_exec", "weight": 0.85, "tests": [
                {"code": "import json; print(json.dumps(analyze_logs(''), sort_keys=True))",
                 "expect": '{"errors": 0, "levels": {}, "top": ""}'},
                {"code": "import json; print(json.dumps(analyze_logs('[ERROR] api_svc timeout'), sort_keys=True))",
                 "expect": '{"errors": 1, "levels": {"ERROR": 1}, "top": "api_svc"}'},
                {"code": ("import json; print(json.dumps(analyze_logs("
                           "'[INFO] auth_svc ok\\n[INFO] db_svc ok\\n[ERROR] auth_svc boom'), sort_keys=True))"),
                 "expect": '{"errors": 1, "levels": {"ERROR": 1, "INFO": 2}, "top": "auth_svc"}'},
                # 并列取字典序最小 (zebra vs alpha 各 1 次)
                {"code": ("import json; print(json.dumps(analyze_logs("
                           "'[WARN] zebra slow\\n[WARN] alpha ok'), sort_keys=True))"),
                 "expect": '{"errors": 0, "levels": {"WARN": 2}, "top": "alpha"}'},
                # 空行容错 + DEBUG 计数
                {"code": ("import json; print(json.dumps(analyze_logs("
                           "'\\n[DEBUG] cache hit\\n  \\n[DEBUG] cache miss'), sort_keys=True))"),
                 "expect": '{"errors": 0, "levels": {"DEBUG": 2}, "top": "cache"}'},
                {"code": ("import json; print(json.dumps(analyze_logs("
                           "'[ERROR] a x\\n[ERROR] b x\\n[WARN] a y'), sort_keys=True))"),
                 "expect": '{"errors": 2, "levels": {"ERROR": 2, "WARN": 1}, "top": "a"}'},
            ]},
        ],
        max_tokens=1536,
        notes=("V6.23l: 多步流水线 — 解析行 → 聚合级别/组件 → 并列挑字典序最小。"
               "纯确定性, 沙箱 6 个 test 覆盖 空/单行/多组件/并列/空行容错/多错误。"),
    ),
    Question(
        id="c7_state_machine",
        dimension="code",
        weight=1.0,
        prompt=("用 Python 实现函数 apply_chain(start, events)。任务状态机合法转移：\n"
                "draft --submit--> review\n"
                "review --approve--> published\n"
                "review --reject--> draft\n"
                "published --unpublish--> draft\n"
                "draft --delete--> deleted\n"
                "review --delete--> deleted\n"
                "其他组合（含 deleted 状态的任何操作、published 的 delete 等）保持当前状态不变（忽略）。"
                "start 为初始状态字符串，events 为操作字符串列表，依次执行，返回最终状态字符串。"
                "只输出代码块，不要解释。"),
        grader=[
            {"type": "code_static", "weight": 0.15,
             "must_compile": True, "must_contain": ["def apply_chain"]},
            {"type": "code_exec", "weight": 0.85, "tests": [
                {"code": "print(apply_chain('draft', []))", "expect": "draft"},
                {"code": "print(apply_chain('draft', ['submit', 'approve']))", "expect": "published"},
                # 含拒绝回退的多步链
                {"code": "print(apply_chain('draft', ['submit', 'reject', 'submit', 'approve']))",
                 "expect": "published"},
                # 非法转移忽略 (review 无 unpublish)
                {"code": "print(apply_chain('review', ['submit', 'unpublish']))", "expect": "review"},
                # published 无 delete → 忽略
                {"code": "print(apply_chain('published', ['delete']))", "expect": "published"},
                # 正向覆盖 unpublish 回退 (漏该转移的实现会测出)
                {"code": "print(apply_chain('published', ['unpublish']))", "expect": "draft"},
                # deleted 终态, 任何操作不复活
                {"code": "print(apply_chain('deleted', ['submit', 'approve']))", "expect": "deleted"},
                {"code": "print(apply_chain('review', ['delete']))", "expect": "deleted"},
            ]},
        ],
        max_tokens=1536,
        notes=("V6.23l: 状态机 + 多步链 — 转移表 + 忽略非法。沙箱 7 个 test 覆盖 "
               "空链/合法链/回退链/非法忽略/终态不复活/删除分支。"),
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
    # V6.23h: 校准显示 i1/i3/i4 全对 (单约束太易), 仅 i2(50%) 有效 → 加多重约束题。
    Question(
        id="i5_multi_constraint",
        dimension="instruction",
        weight=1.0,
        prompt=("请列出缓存的 3 个优点，必须同时满足以下所有要求：\n"
                "1. 共 3 行，每行一个优点\n"
                "2. 每行以「1. 」「2. 」「3. 」开头（数字+点+一个空格）\n"
                "3. 每行不超过 20 个字（不含行首编号）\n"
                "4. 全文不得出现任何英文字母\n"
                "5. 不要输出标题、结尾或其他任何内容"),
        grader={"type": "constraints", "min_lines": 3, "max_lines": 3,
                "must_match": [r"(?m)^\s*1\.\s", r"(?m)^\s*2\.\s",
                               r"(?m)^\s*3\.\s"],
                "must_not_match": [r"[A-Za-z]"]},
        max_tokens=512,
        notes=("V6.23h: 5 重约束组合 (行数+编号前缀+字数+禁英文+无冗余)。"
               "⚠️ constraints grader 用 re.search 全文, 行首锚点 ^ 必须加 (?m) "
               "多行模式 — 否则只匹配第一行, 第 2/3 行编号检测永远失败 "
               "(已用 Python 验证: r'^\\s*2\\.\\s' 对正确样本也 False)。"
               "⚠️ 2026-12-05 首轮实测 4 模型同为 0.86: 误加的 must_match '缓存' "
               "不合理 — 题问\"列出缓存的优点\", 优点描述本身不含'缓存'二字很正常。"
               "已移除该条 (否则任何合规答案都永远 0.86)。"),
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
    # V6.23f: 旗舰区分题 — 现有 2 题是"单纯检索"(flash 全对), 加需辨别干扰针的题。
    Question(
        id="l3_distractor",
        dimension="long_context",
        weight=1.0,
        prompt=("根据上面的长文回答：文中项目预算的**最终值**是多少万元？只写数字，不要输出其他内容。"),
        context={"type": "needle", "position": "spread", "filler_units": 600,
                 "needles": ["补充说明：项目预算初值为 96 万元。",
                             "补充说明：项目预算经修订后最终为 128 万元。",
                             "补充说明：早期讨论曾提议预算 200 万元（已否决）。"]},
        grader={"type": "regex", "pattern": r"^\s*128\s*(万元)?\s*[。.]?\s*$"},
        max_tokens=256,
        notes=("V6.23f 旗舰区分题: 干扰针辨别 — 3 根针含初值(96)/最终值(128)/已否决值(200), "
               "需理解'最终值'语义而非取任一数字。filler 加到 600 段 (~24k 字) 增大检索难度。"
               "小模型常答 96 或 200。grader 要求精确 128 (排除其他干扰值)。"),
    ),
    # V6.23h: 校准显示 l1(80% 通过)有效但 l2/l3 全对 → 加长 filler + 跨针聚合。
    Question(
        id="l4_long_distractor",
        dimension="long_context",
        weight=1.0,
        prompt=("根据上面的长文回答：文中项目工期的**最终值**是多少天？只写数字，不要输出其他内容。"),
        context={"type": "needle", "position": "spread", "filler_units": 2000,
                 "needles": ["补充说明：项目工期初值为 45 天。",
                             "补充说明：项目工期经评审后最终定为 72 天。",
                             "补充说明：早期方案曾提议工期 90 天（已放弃）。",
                             "补充说明：另有备用方案工期 60 天（未采纳）。"]},
        grader={"type": "regex", "pattern": r"^\s*72\s*(天)?\s*[。.]?\s*$"},
        max_tokens=256,
        notes=("V6.23h: 长上下文加难 — filler 600→2000 段 (~80k 字) + 4 根针 "
               "(初值45/最终72/已放弃90/未采纳60)。答案 72。l3 用 600 段全对, "
               "本题靠更长上下文 + 更多干扰值拉开。"),
    ),
    Question(
        id="l5_cross_needle_sum",
        dimension="long_context",
        weight=1.0,
        prompt=("根据上面的长文回答：文中提到的三个部门预算之和是多少万元？"
                "只输出一个数字，不要输出其他内容。"),
        context={"type": "needle", "position": "spread", "filler_units": 1500,
                 "needles": ["补充说明：研发部预算为 135 万元。",
                             "补充说明：市场部预算为 248 万元。",
                             "补充说明：运维部预算为 97 万元。"]},
        grader={"type": "regex", "pattern": r"^\s*480\s*(万元)?\s*[。.]?\s*$"},
        max_tokens=256,
        notes=("V6.23h: 跨针聚合 — 需找到 3 根分散的针 (135/248/97) 并求和 = 480。"
               "比单纯检索难: 模型可能只答一个值或加错。filler 1500 段 (~60k 字)。"),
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
    # V6.23f: 旗舰区分题 — 现有 2 题 (认色/象限) flash 全对, 加需要空间计数 + 定位的题。
    Question(
        id="m3_grid_count",
        dimension="multimodal",
        weight=1.0,
        prompt=("这张图是一个 3×3 的网格（3 行 3 列），部分格子是红色，其余是白色。"
                "请数出红色格子的总数，只输出一个数字，不要输出其他内容。"),
        image={"type": "grid", "cells": [
            ["red", None, "red"],
            [None, "red", None],
            ["red", None, None],
        ]},
        grader={"type": "regex", "pattern": r"^\s*4\s*(个)?\s*[。.]?\s*$"},
        max_tokens=128,
        notes=("V6.23f 旗舰区分题: 网格计数 — 需视觉定位 + 计数 (4 个红格: 左上/右上/中心/左下)。"
               "m4 实测 m1_solid 答错 (浅绿色), 小模型在计数题上更易错 (漏数/多数)。"
               "grader 要求精确 4。"),
    ),
    Question(
        id="m4_grid_position",
        dimension="multimodal",
        weight=1.0,
        prompt=("这张图是一个 3×3 的网格（3 行 3 列）。"
                "请按 从上到下、从左到右 的顺序，输出所有**蓝色**格子所在的行列位置，"
                "格式为「行,列」，多个之间用分号分隔（如 1,2;3,3）。不要输出其他内容。"),
        image={"type": "grid", "cells": [
            [None, "blue", None],
            [None, None, None],
            ["blue", None, "blue"],
        ]},
        grader={"type": "regex", "pattern": r"1\s*[,，]\s*2\s*[;；]\s*3\s*[,，]\s*1\s*[;；]\s*3\s*[,，]\s*3"},
        max_tokens=256,
        notes=("V6.23f 旗舰区分题: 网格定位 — 需视觉坐标映射 + 顺序输出 "
               "(蓝格在 1行2列 / 3行1列 / 3行3列)。比 m2_quadrant 更难 (需行列编号推理)。"),
    ),
    # V6.23h: 校准显示 m1-m4 全对 (3-4 个 vision 模型都满分) → 加大网格 + 序列读取。
    Question(
        id="m5_grid4_count",
        dimension="multimodal",
        weight=1.0,
        prompt=("这张图是一个 4×4 的网格（4 行 4 列），部分格子是红色，其余是白色。"
                "请数出红色格子的总数，只输出一个数字，不要输出其他内容。"),
        image={"type": "grid", "cells": [
            ["red", None, "red", None],
            [None, "red", None, "red"],
            ["red", None, None, None],
            [None, None, "red", None],
        ]},
        grader={"type": "regex", "pattern": r"^\s*6\s*(个)?\s*[。.]?\s*$"},
        max_tokens=128,
        notes=("V6.23h: 4×4 网格计数 — 16 格中 6 个红格 (已用 Python 验证)。"
               "比 m3 (3×3 数 4 个) 更难: 格子多易漏数/多数, 需视觉扫描准确性。"),
    ),
    Question(
        id="m6_grid_sequence",
        dimension="multimodal",
        weight=1.0,
        prompt=("这张图是一个 2×3 的网格（2 行 3 列），每个格子是红/绿/蓝之一。"
                "请按 第 1 行从左到右、第 2 行从左到右 的顺序，"
                "输出 6 个颜色名，用中文逗号分隔，不要输出其他内容。"),
        image={"type": "grid", "cells": [
            ["blue", "red", "green"],
            ["green", "blue", "red"],
        ]},
        grader={"type": "regex", "pattern": r"蓝\s*[,，]\s*红\s*[,，]\s*绿\s*[,，]\s*绿\s*[,，]\s*蓝\s*[,，]\s*红"},
        max_tokens=256,
        notes=("V6.23h: 网格序列读取 — 需按行扫描 6 格并保持顺序 "
               "(蓝,红,绿,绿,蓝,红)。比 m2_quadrant (4 象限) 需更细的逐格定位。"),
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
