"""模型评测模块 (P1, 2026-12-04)

定位: 轻量自建评测 — 给新模型出定级报告, 用一段时间后按使用数据修正.
不做成"测评机构"级别: 题库小 (16 题 / 5 维)、评分器脚本优先 + LLM 裁判兜底.

分层 (各层可独立单测):
- question_bank: 版本化题库 (改题必须 bump BANK_VERSION, 否则历史报告不可比)
- graders:       单题评分器 (exact / regex / json / constraints / code_static / llm_judge)
- scoring:       维度分 → 总分 → 定级建议 (对齐 registry 的 T0/T1/T2 语义)
- runner:        跑题 (复用路由选渠道 + 上游直调, 不经网关回环)
- report:        落库 + 报告组装

不在 P1 范围: 自动入组 (P2)、usage_logs 数据回流修正 (P3)。
"""

from evaluation.question_bank import BANK_VERSION, DIMENSIONS, QUESTIONS, Question

__all__ = ["BANK_VERSION", "DIMENSIONS", "QUESTIONS", "Question"]
