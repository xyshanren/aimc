"""离线路由特征 / 缓存 (V6.x 2026-12-31, Phase 3-3 先导; **未接入路由热路径**)

背景 (transcript-corpus/sensenova-decision-plan.md §2.6 / 用户 2026-12-31 拍板):
- 路由热路径暂不调决策模型 (延迟 + 失败面 + 门槛未达); 先做「离线特征 / 缓存」:
  - 廉价特征: 从请求摘要文本抽长度 / 代码 / 工具 / 图片 / 消息数等 (零成本)
  - 精确缓存: 同 prompt_digest 的决策输出 (shadow 跑批产出) 可直接复用
  - 特征空间 kNN: 用 shadow 特征库预测档位 / 难度 (无需 LLM 调用)
- 本模块只读、纯函数为主; 路由层 (gateway/router.py) 不引用它。是否接入由 Phase 3
  升级门槛决定 (门槛未达 → 保持离线)。

特征库文件: transcript-corpus/shadow/routing_features_<date>.jsonl
(由 sensenova_decision_shadow.py features 子命令构建)
"""
from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Iterable, Optional

_HDR_RE = re.compile(
    r"消息数=(\S+)\s+用户轮次=(\S+)\s+工具调用=(有|无)\s+含代码=(是|否)\s+"
    r"含图片=(是|否)\s+请求字符数=(\S+)"
)
_CODE_FENCE_RE = re.compile(r"```")
_URL_RE = re.compile(r"https?://\S+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")

FEATURE_KEYS = ("chars", "n_messages", "user_turns", "has_tools", "has_code",
                "has_image", "n_code_fences", "n_urls", "cjk_ratio")


def _int_or_none(s: str) -> Optional[int]:
    try:
        return int(s)
    except (TypeError, ValueError):
        return None


def extract_prompt_features(state_text: str) -> dict:
    """从请求摘要文本 (shadow state) 抽廉价特征 — 纯字符串运算, 无模型调用"""
    text = state_text or ""
    m = _HDR_RE.search(text)
    feats = {
        "chars": len(text),
        "n_messages": None,
        "user_turns": None,
        "has_tools": 0,
        "has_code": 0,
        "has_image": 0,
        "n_code_fences": len(_CODE_FENCE_RE.findall(text)),
        "n_urls": len(_URL_RE.findall(text)),
        "cjk_ratio": round(
            len(_CJK_RE.findall(text)) / max(1, len(text)), 4),
    }
    if m:
        feats["n_messages"] = _int_or_none(m.group(1))
        feats["user_turns"] = _int_or_none(m.group(2))
        feats["has_tools"] = 1 if m.group(3) == "有" else 0
        feats["has_code"] = 1 if m.group(4) == "是" else 0
        feats["has_image"] = 1 if m.group(5) == "是" else 0
    return feats


def _vec(feats: dict) -> list[float]:
    """数值特征向量 (log 压缩长尾计数)"""
    return [
        math.log1p(max(0, int(feats.get("chars") or 0))),
        math.log1p(max(0, int(feats.get("n_messages") or 0))),
        math.log1p(max(0, int(feats.get("user_turns") or 0))),
        float(feats.get("has_tools") or 0),
        float(feats.get("has_code") or 0),
        float(feats.get("has_image") or 0),
        math.log1p(max(0, int(feats.get("n_code_fences") or 0))),
        math.log1p(max(0, int(feats.get("n_urls") or 0))),
        float(feats.get("cjk_ratio") or 0.0),
    ]


def load_feature_index(path: str) -> dict[str, dict]:
    """读特征库 jsonl → {prompt_digest: record}; 文件不存在/坏行跳过"""
    index: dict[str, dict] = {}
    p = Path(path)
    if not p.exists():
        return index
    with p.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            d = rec.get("prompt_digest")
            if isinstance(d, str) and d:
                index[d] = rec
    return index


def lookup_exact(prompt_digest: str, index: dict[str, dict]) -> Optional[dict]:
    """同 prompt 精确命中缓存 (零调用); 未命中返回 None"""
    if not prompt_digest or not index:
        return None
    return index.get(prompt_digest)


def _standardize(records: list[dict]) -> tuple[list[float], list[float]]:
    vecs = [_vec(r.get("features") or {}) for r in records]
    if not vecs:
        return [], []
    dim = len(vecs[0])
    means = [sum(v[i] for v in vecs) / len(vecs) for i in range(dim)]
    stds = []
    for i in range(dim):
        var = sum((v[i] - means[i]) ** 2 for v in vecs) / len(vecs)
        stds.append(math.sqrt(var) or 1.0)
    return means, stds


def _norm(vec: list[float], means: list[float], stds: list[float]) -> list[float]:
    return [(vec[i] - means[i]) / stds[i] for i in range(len(vec))]


def knn_predict(features: dict, index: Iterable[dict], k: int = 5,
                exclude_digest: Optional[str] = None) -> Optional[dict]:
    """特征空间 kNN 预测: 返回 {tier, difficulty, neighbors, dist}

    - 邻居记录需含 features 与 decision.tier.choice (缺失的跳过)
    - 距离 = 标准化欧氏距离; 投票权重 = 1/(d+1e-6)
    """
    neighbors = [
        r for r in index
        if (r.get("decision") or {}).get("tier", {}).get("choice")
        and r.get("prompt_digest") != exclude_digest
    ]
    if not neighbors:
        return None
    means, stds = _standardize(neighbors)
    q = _norm(_vec(features), means, stds)
    scored = []
    for r in neighbors:
        v = _norm(_vec(r.get("features") or {}), means, stds)
        d = math.sqrt(sum((a - b) ** 2 for a, b in zip(q, v)))
        scored.append((d, r))
    scored.sort(key=lambda x: x[0])
    top = scored[:k]
    votes: dict[str, float] = {}
    diffs = []
    for d, r in top:
        tier = r["decision"]["tier"]["choice"]
        votes[tier] = votes.get(tier, 0.0) + 1.0 / (d + 1e-6)
        ds = (r["decision"].get("difficulty") or {}).get("score")
        if isinstance(ds, (int, float)):
            diffs.append(float(ds))
    best_tier = max(votes.items(), key=lambda kv: kv[1])[0]
    return {
        "tier": best_tier,
        "difficulty": round(sum(diffs) / len(diffs), 2) if diffs else None,
        "neighbors": [r.get("prompt_digest") for _, r in top],
        "dist": round(top[0][0], 4),
    }
