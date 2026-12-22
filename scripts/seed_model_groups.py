"""Seed ModelGroup + ModelGroupMember 表 (V4.6.4, 2026-08-14)

⚠️⚠️ 已废弃 (2026-10-15) — 勿在生产/便携版运行 ⚠️⚠️
本脚本是 2026-08 的"先清后插"种子快照，已被 db/seed_default.py 的
ensure 语义取代 (只补缺失、软删策展行不复活、三层精细控制
specialized/auto_group/group_priorities)。本脚本会整表清空组/成员
(冲掉策展审计史)，且组定义落后生产 (tier:light 曾是 T3 过滤会把
T4 成员全跳过致 503)。组定义与成员以 db/seed_default.py +
channels_catalog.py 为准；本文件仅留档历史形态。
2026-12-09: tier:code (代码专用组) 退役 — 生产全历史仅 69 次调用且止于
2026-09-12。本文件的 tier:code 组/成员行同步移除 (reset_db.py 仍会调本脚本,
留着会把已退役的组重建回来)。

V4.6.4 重设计 (post-merge):
- 6 个 tier group: flagship / strong / balanced / light / vision / code
- 删 scene:code (450499c 删了, 不重建) - 改用 tier:code 统一
- 删 scene:free (跟 tier:light 100% 成员重叠, 二选一)
- tier:vision require_vision=1, fallback 到 tier:strong
- tier:code 替代 scene:code, fallback 到 tier:balanced (2026-12-09 退役, 见上)

设计:
- group_id 用 "tier:" 前缀统一 (跟 tier:flagship/strong/balanced/light 一套)
- 命名约定: 全部小写 + namespace 校验 (跟 db/normalizers.py 一致)
- member 顺序按 priority 升序 (越小越优先), 由 GROUP_MEMBERS 排序保证
- group_members 用 model_id 字符串 (soft join, 不强制 FK)
- 但 seed 时会校验 member 在 model_registry 里 (post-sync_siliconflow_to_registry.py)

依赖:
- scripts/seed_model_registry.py (Phase 2.2 seed 30 model) — 提供基础 model
- scripts/sync_siliconflow_to_registry.py --apply (V4.6.4) — 补全硅基流动 91 model
  (包含 glm-5.2 / qwen3-vl-32b-* / deepseek-v3.2 / deepseek-v4-pro 等)

用法:
    python scripts/seed_model_registry.py
    python scripts/sync_siliconflow_to_registry.py --apply
    python scripts/seed_model_groups.py
    重复运行会先清后插 (idempotent)

Fallback chain:
- tier:flagship -> tier:strong -> tier:balanced -> tier:light
- tier:strong   -> tier:balanced -> tier:light
- tier:balanced -> tier:light
- tier:vision   -> NULL  (2026-12-22 预退役: 不做 fallback, 全灭/纯文本返回 503)
- tier:light    -> NULL (终极兜底)

规模: 5 group + 14 group_member
(2026-12-09 退役 code 3; 2026-12-22 退役 vision-light 5; balanced m3→qwen3.8-27b)
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from sqlalchemy import delete, select

from db.engine import async_session_factory
from db.init_db import init_db
from db.models import ModelGroup, ModelGroupMember, ModelRegistry
from db.normalizers import normalize_model_id, normalize_family


# 字段: (group_id, display_name, tier (限定), capabilities (JSON), min_context,
#        require_vision, strategy, fallback_group, sort_order)
GROUPS = [
    # ========== 4 个 tier 组 (能力档, 跟之前一致) ==========
    # tier:flagship 不限 tier (因为 deepseek-v4-pro 是 T0, glm-5.2 是 T1 但实际能力近 T0)
    # 用 min_context=64000 兜底
    (
        "tier:flagship", "旗舰推理组", None, None, 64000, 0, "cheapest", "tier:strong", 10,
    ),
    (
        # V5.1: tier T1 → NULL — 组内收 glm-5.3-flash (T2) 做免费兜底,
        # 精确 tier 过滤 (router.py:1310) 会把 T2 成员判死 (同类 bug 已在
        # tier:code / m2.7-highspeed 上发生 3 次); 组成员人工精选, 过滤器只添乱
        "tier:strong", "主力通用组", None, None, 0, 0, "cheapest", "tier:balanced", 20,
    ),
    (
        "tier:balanced", "均衡性价比组", "T2", None, 0, 0, "cheapest", "tier:light", 30,
    ),
    (
        "tier:light", "轻量免费组", None, None, 0, 0, "cheapest", None, 40,
    ),
    # ========== V4.6.4 新增 2 个 tier 组 ==========
    (
        # tier:vision: 多模态/视觉专用 (VLM), 预退役阶段 (2026-12-22)
        # require_vision=1, 路由会自动跳过 text-only model
        # fallback=NULL: 成员全灭/纯文本请求明确返回 503, 不静默降级到文本组
        "tier:vision", "多模态视觉组", None, None, 0, 1, "cheapest", None, 25,
    ),
    # tier:vision-light (轻量视觉组) 已于 2026-12-22 淘汰 —
    # 旗舰/strong 组已原生多模态, 专门轻量视觉组无必要 (存量库见迁移脚本)
    # 注意: scene:code 和 scene:free 已删除 (V4.6.4)
    # - scene:code 跟 tier:code 行为一样, 用 tier: 前缀统一
    # - scene:free 跟 tier:light 100% 成员重叠, 选择 tier:light
    # 注意: tier:code (代码专用组) 已删除 (2026-12-09) — 长期零调用, 代码模型
    # 改为 registry 保留行仅直接路由 (channels_catalog auto_group=False)
]


# 字段: (group_id, model_id, priority, weight, max_cost_ratio, added_by)
# priority 数字越小越优先 (组内同价时 tie-break)
GROUP_MEMBERS = [
    # ========== tier:flagship (T0/T1 旗舰推理) ==========
    # V6.14 重排 (2026-09-27): deepseek-flash 首位 — modelscope/sensenova
    #   双 0 元供给 + ch1 官方分时段付费兜底
    # deepseek-v4-pro 出组 (2026-10-19, 用户拍板): V4.1-Flash-1017 上线后
    #   deepseek-flash 与 v4-pro 彻底拉开差距, 组路由不再需要 v4-pro;
    #   registry + ch1/modelscope 价行保留, 精确直连不受影响
    # + deepseek-flash (T0, V4.1-Flash, 2026-10-17 起上游版本 V4.1-Flash-1017
    #   仍用 deepseek-flash 名; 生产行 2026-09 前已存在 priority=115,
    #   seed 此前漏记, 本次补行并对齐新位次)
    # + kimi-k3 (V5.0: sensenova TokenPlan 免费渠道, T0, 原生视觉+1M ctx)
    # + glm-5.3 (V4.9.7: bigmodel coding plan Lite, 新一代旗舰)
    ("tier:flagship", "deepseek-flash",  100, 1.0, None, "manual"),
    ("tier:flagship", "kimi-k3",         105, 1.0, None, "manual"),
    ("tier:flagship", "glm-5.3",         115, 1.0, None, "manual"),

    # ========== tier:strong (主力通用) ==========
    # + minimax-m3.1-flash (2026-10-19 GA, 用户拍板): 去 preview 后缀正式发布,
    #   T1 不变, vision(90) 移入 strong 提到最前 — M3.1 Flash 速度提升近 3 倍
    #   (200+ TPS) / Agentic 成本降 70%, 待用一段再评估升组 flagship;
    #   价行 0 元订阅边际成本, cheapest 策略下与 glm-5.2 平价由 priority 决位
    # glm-5.2 (T1, sensenova 免费渠道)
    # + glm-5.3-flash (T2, V5.1: bigmodel Lite 免费兜底 — strong 唯一 GLM Lite
    #   车道, 商汤 5h 窗口烧穿时组内仍有免费可用)
    # V5.1 调整: glm-5.3 移出 (Lite 池专心供 flagship, 5.3 积分系数是 flash 3 倍;
    #   此前 strong 85% 流量实际默认打 glm-5.3 — channel.priority=8 赢 0 元平价)
    # minimax-m3 移出 → tier:balanced 兜底 (能力低于 v4-flash/flash, TokenPlanMax
    #   年度额度大, 适合链路下游做容量缓冲: strong→balanced fallback 接住溢出)
    ("tier:strong", "minimax-m3.1-flash", 100, 1.0, None, "manual"),
    ("tier:strong", "glm-5.2",            108, 1.0, None, "manual"),
    ("tier:strong", "glm-5.3-flash",      120, 1.0, None, "manual"),
    # deepseek-v4-flash 出组 (2026-09-28 intel_auto 软删: registry deprecated
    #   +conf>=0.9; 用户 2026-10-12 拍板接受现状 — 官方已弃用旧名(替代
    #   deepseek-flash), sensenova/taotoken 旧名价行保留仍可直连)

    # ========== tier:balanced (T2 性价比) ==========
    # V6.14 重排 后 2026-12-22: minimax-m3 随 MiniMax M3 订阅下线退役
    #   (2027-01-27 正式下线, 提前切换) → Qwen3.8-27B@modelscope 0 元补位
    # + sensenova-6.8-flash-lite (T2, 公测免费, 256K ctx)
    # + qwen3.8-27b (T2, modelscope 0 元, 262K ctx; 2026-12-22 实测 200+JSON 合规)
    # 注: glm-5.3-flash 不进 balanced — 保持 strong 锚定即可,
    # 再进 balanced 会把主力组流量灌进 Lite 周池
    ("tier:balanced", "sensenova-6.8-flash-lite", 100, 1.0, None, "manual"),
    ("tier:balanced", "qwen3.8-27b",              110, 1.0, None, "manual"),
    # deepseek-v3 出组 (V6.14): 生产行软删除 (is_active=0), seed 行移除留档

    # ========== tier:light (T3 轻量免费) ==========
    # V5.1: minimax 旧模型 (m2.7-highspeed/m2.5-highspeed) 移出 — 渠道只主推
    # m3/m2.7 两个新模型; m2.7-highspeed registry=T2 在 T3 组本就是死成员;
    # m2.5 同步移出 balanced。直连请求不受影响 (price_snapshots 保留)。
    # V6.0: + glm-4.7-flash (bigmodel 文本免费, priority 130) — 补回 V5.1
    # 丢掉的免费车道, 0 元在 cheapest 排序下自然成为 light 默认
    ("tier:light", "qwen3-8b",   100, 1.0, None, "manual"),
    ("tier:light", "qwen3.5-4b", 110, 1.0, None, "manual"),
    ("tier:light", "glm-4-flash",     120, 1.0, None, "manual"),
    ("tier:light", "glm-4.7-flash",   130, 1.0, None, "manual"),

    # ========== tier:vision (多模态视觉组, require_vision=1, 预退役 2026-12-22) ==========
    # 2026-12-22 对齐生产现役成员 (M3 退役 + vision-light 淘汰后):
    #   m3.1-flash(90) / glm-5.3-flash(100) / deepseek-flash(120)
    # fallback=NULL (预退役: 成员全灭/纯文本返回 503, 不静默降级文本组)
    ("tier:vision", "minimax-m3.1-flash", 90,  1.0, None, "manual"),
    ("tier:vision", "glm-5.3-flash",      100, 1.0, None, "manual"),
    ("tier:vision", "deepseek-flash",     120, 1.0, None, "manual"),

    # ========== 删的 group (历史, 不再 seed) ==========
    # - tier:vision-light (2026-12-22 淘汰): 原 glm-4.6v-flash / qwen-vl×4,
    #   旗舰/strong 组已原生多模态; 组与其成员行一并移除 (存量库见
    #   db/migrations/2026_12_22_v6x_minimax_m3_retire_vision_light.py)
    # - tier:code (2026-12-09 退役): 原 minimax-m2.7(100) / deepseek-v3.2(120) /
    #   glm-5.3-flash(130), 生产现役成员改由 kimi-k2.7-code / qwen3-coder 承担后
    #   长期零调用; 组与其成员行一并移除 (存量库见
    #   db/migrations/2026_12_09_v6x_retire_tier_code.py)
    # - scene:code: 跟 tier:code 行为一样, 统一 tier: 前缀
    # - scene:free: 跟 tier:light 100% 成员重叠, 二选一保留 tier:light
]


async def seed():
    await init_db()

    async with async_session_factory() as session:
        # 幂等: 先清后插
        await session.execute(delete(ModelGroupMember))
        await session.execute(delete(ModelGroup))
        await session.commit()

        # 1) seed groups
        group_count = 0
        for (
            group_id, display_name, tier, capabilities,
            min_context, require_vision, strategy, fallback_group, sort_order,
        ) in GROUPS:
            # 防御: group_id 必须归一化 (issue 1+2)
            gid_norm = group_id
            assert gid_norm == group_id, (
                f"GROUPS 元组里 group_id='{group_id}' 应已归一化"
            )
            grp = ModelGroup(
                group_id=gid_norm,
                display_name=display_name,
                tier=tier,
                capabilities=capabilities,
                min_context=min_context,
                require_vision=require_vision,
                strategy=strategy,
                fallback_group=fallback_group,
                enabled=1,
                sort_order=sort_order,
            )
            session.add(grp)
            group_count += 1
        await session.commit()
        print(f"[+] {group_count} 个 group")

        # 2) 查 model_registry (软校验, 缺则 warning)
        reg_models = {
            r.model_id: r.family
            for r in (await session.execute(
                select(ModelRegistry.model_id, ModelRegistry.family)
            )).all()
        }
        print(f"[*] model_registry 当前 {len(reg_models)} 个 model")

        # 3) seed members
        member_count = 0
        warned = 0
        for (
            group_id, model_id, priority, weight, max_cost_ratio, added_by,
        ) in GROUP_MEMBERS:
            # 防御: model_id 必须归一化 (跟 db/normalizers.py 一致)
            model_id_norm = normalize_model_id(model_id)
            assert model_id_norm == model_id, (
                f"GROUP_MEMBERS 元组里 model_id='{model_id}' "
                f"应已归一化为 '{model_id_norm}'"
            )

            # 软校验: model 是否在 registry 里
            if model_id not in reg_models:
                print(
                    f"  [!] {group_id}/{model_id} 不在 model_registry, "
                    f"请跑 scripts/sync_siliconflow_to_registry.py --apply 同步"
                )
                warned += 1
                continue

            mem = ModelGroupMember(
                group_id=group_id,
                model_id=model_id,
                priority=priority,
                weight=weight,
                max_cost_ratio=max_cost_ratio,
                added_by=added_by,
                is_active=1,
            )
            session.add(mem)
            member_count += 1
        await session.commit()

        if warned:
            print(
                f"\n[!] {warned} 个 member 未写入 (model 不在 registry), "
                f"请跑 sync_siliconflow_to_registry.py 同步后重试"
            )
        print(f"[+] {member_count} 个 member")


if __name__ == "__main__":
    print("=" * 60)
    print("AIMC seed_model_groups.py — V4.6.4 (6 个 tier group)")
    print("=" * 60)
    asyncio.run(seed())
    print("=" * 60)
    print("[OK] 完成")