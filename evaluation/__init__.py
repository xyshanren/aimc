"""评测模块 (V6.24, 2026-12-06)

静态题库评测 (question_bank / runner / graders / scoring / report) 已下线 —
单轮知识/代码问答对现代模型已无区分度, Agent 行为评测更有意义 (用户拍板)。

保留的组件 (按需 import, __init__ 不拉重依赖):
- agent_tasks:    Agent 边界评测任务集 (三族确定性任务)
- agent_runner:   T0/T1 边界评测执行器 (候选闸门 + 采样 + 落库)
- sandbox:        确定性判定沙箱 (AST 白名单 + 受限子进程)
- usage_feedback: P3 用量回流修正建议
- constants:      能力档序单一事实源 (TIER_ORDER)
- upstream:       锁渠道直调上游 helper (HTTP + 出站护栏)
"""

__all__: list[str] = []