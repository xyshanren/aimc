"""评测共享常量 (V6.24, 2026-12-06)

静态题库评测模块已下线, 但能力档序仍是 registry 语义的单一事实源 —
P3 用量回流 (usage_feedback) 与 P2 入组预检 (group_apply) 都要用它。
独立成常量模块, 避免引入整个计分层。
"""

from __future__ import annotations

# 能力档序 (单一事实源: group_apply 入组校验与 usage_feedback 升降档共用)
TIER_ORDER = ["T0", "T1", "T2", "T3"]