"""评测运行器 — 复用路由选渠道 + 上游直调 (不经网关回环)

为什么不走网关回环 (parser.py 那种 127.0.0.1 自调用)?
- 评测要测"这个模型本身的真实能力", 回环会把副产物混进来: 组路由/降级/failover
  可能换渠道或换模型, 报告却记在目标模型头上;
- 直调一次锁死一个渠道 (与生产路由同源的 select_channel), 结果可复现。
代价: 评测流量不落 usage_logs — 由评测表自己记账 (report.py), 且触发入口
(看板/CLI) 是低频人工动作, 不产生持续计量盲区。

渠道选择一致性:
- 每轮评测只解析一次渠道 (run 开始处), 之后所有题都打同一渠道;
- 上游模型名取 price 行的 raw_model_id (select_channel 注入的 _channel_model)。

安全:
- 出站 URL 只允许 http/https 且打公网地址 (复用 gateway/embeddings 的护栏),
  拒绝 localhost/环回/私有/保留地址 — 评测只打渠道 base_url, 不允许任意 URL。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Optional

import httpx

from config import settings
from evaluation.graders import grade_question
from evaluation.images import build_image
from evaluation.question_bank import BANK_VERSION, QUESTIONS, Question
from evaluation.scoring import (
    QuestionResult,
    TierSuggestion,
    coverage,
    dimension_scores,
    effective_score,
    suggest_tier,
    total_score,
)

logger = logging.getLogger(__name__)

# 渠道选择探针用的 1x1 透明图 — 让 select_channel 把模型按"多模态请求"形态路由
_1PX_PNG = ("data:image/png;base64,"
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")


@dataclass
class EvalResult:
    """一轮评测的完整结果 (runner 产出, report.py 负责落库)."""
    model: str
    bank_version: str
    started_at: float                # unix ts
    results: list[QuestionResult]
    channel_name: Optional[str] = None
    upstream_model: Optional[str] = None
    channel_error: str = ""          # 渠道解析/连通失败时非空
    model_modality: Optional[str] = None
    errors: int = 0                  # 调用失败的题目数 (计 0 分)

    def summary(self) -> dict:
        dims = dimension_scores(self.results)
        total = total_score(dims, covered_dims=dims.keys())
        # V6.23g: error_rate = errored 题 / 总题数 (供给侧故障比例, 供定级降档)
        n = len(self.results)
        error_rate = (self.errors / n) if n else None
        sugg = suggest_tier(total, dims, model_modality=self.model_modality,
                            error_rate=error_rate)
        # V6.23m: 实得分 (errored 按 0) + 覆盖率 — 诚实视图, 让"供给失败抬分"
        # 可见 (qwen3.5-4b: 能力 0.9647 但实得 ~0.70, text 模态覆盖 27/33)。
        eff = effective_score(self.results)
        cov = coverage(self.results)
        return {
            "model": self.model,
            "bank_version": self.bank_version,
            "total": total,
            "effective_total": eff,
            "coverage": cov,
            "dimension_scores": dims,
            "tier": sugg.tier,
            "group": sugg.group,
            "confidence": sugg.confidence,
            "notes": sugg.notes,
            "errors": self.errors,
            "error_rate": error_rate,
            "channel_name": self.channel_name,
            "upstream_model": self.upstream_model,
            "channel_error": self.channel_error,
        }


# ============================================================ 消息构造

def _needle_context(spec: dict) -> str:
    """长上下文题目的正文: 填充段 + 针.

    spec: {"type": "needle", "needles": [...], "position": "middle"|"spread",
           "filler_units": 300}
    填充段是固定模板 + 段序号 (防上游去重把正文折叠掉), 每段 ~40 字。
    """
    units = int(spec.get("filler_units", 300))
    needles = list(spec.get("needles", []))
    pos = spec.get("position", "middle")
    if pos == "spread":
        # 针均匀散开 (含首尾), 双针
        slot = max(1, units // (len(needles) + 1))
        needle_at = {(i + 1) * slot: n for i, n in enumerate(needles)}
    else:  # middle: 全部针埋在正中段
        mid = max(1, units // 2)
        needle_at = {mid: "\n".join(needles)}

    parts = []
    for i in range(1, units + 1):
        parts.append(f"第{i}段 网关巡检日志：今日各渠道负载平稳，缓存命中率在预期区间，"
                     f"配额与冷却状态均无异常，继续按既定策略调度。")
        if i in needle_at:
            parts.append(needle_at[i])
    return "\n".join(parts)


def build_messages(question: Question, image_data_uri: Optional[str] = None) -> list[dict]:
    text = question.prompt
    if question.context:
        ctx = _needle_context(question.context)
        text = f"{ctx}\n\n{text}"
    if image_data_uri:
        return [{
            "role": "user",
            "content": [
                {"type": "text", "text": text},
                {"type": "image_url", "image_url": {"url": image_data_uri}},
            ],
        }]
    return [{"role": "user", "content": text}]


# ============================================================ 上游调用

def _validate_target(base_url: str) -> bool:
    """出站护栏: 仅 http/https, 拒绝 localhost/环回/私有/保留地址 (Mimosa 基线)."""
    from gateway.embeddings import _validate_upstream_url
    return _validate_upstream_url(base_url)


async def _call_upstream(base_url: str, api_key: str, upstream_model: str,
                         messages: list[dict], max_tokens: int,
                         timeout: float) -> tuple[Optional[dict], Optional[str]]:
    """返回 (json_response | None, error_text | None)."""
    url = f"{base_url.rstrip('/')}/chat/completions"
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload = {
        "model": upstream_model,
        "messages": messages,
        "max_tokens": max_tokens,
        "stream": False,
    }
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout)) as client:
            r = await client.post(url, headers=headers, json=payload)
        if r.status_code != 200:
            body = r.text[:300]
            return None, f"HTTP {r.status_code}: {body}"
        data = r.json()
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            return None, f"响应无 choices[0].message.content: {str(data)[:300]}"
        usage = data.get("usage") or {}
        return {
            "content": content,
            "prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens"),
        }, None
    except (httpx.TimeoutException, httpx.ConnectError, httpx.RemoteProtocolError) as e:
        return None, f"连接失败: {e}"
    except Exception as e:  # 意外异常不吞不炸 — 记入单题结果继续跑
        logger.exception("评测上游调用异常 (base_url=%s)", base_url)
        return None, f"内部异常: {e}"


# ============================================================ LLM 裁判

# V6.23e: 裁判 JSON 解析兜底 — 截断 JSON (max_tokens 不够写完 reason) 用正则
# 捞 score。生产实证: 256 max_tokens + 思考型裁判 → `{"score": 1.0, "reason`
# 截断 → rfind("}") 找不到闭合 → 记 0 分 (14/144 题假 0)。
_JUDGE_SCORE_RE = re.compile(r'"score"\s*:\s*([0-9]*\.?[0-9]+)')


def _parse_judge_json(content: str) -> Optional[tuple[float, str]]:
    """解析裁判输出 → (score, reason) 或 None (无法解析).

    三级: ① 正常 JSON (容忍前后包话) ② 截断 JSON 正则捞 score ③ 失败 None。
    """
    if not content or not content.strip():
        return None
    # ① 完整 JSON: find("{") .. rfind("}")
    start, end = content.find("{"), content.rfind("}")
    if start >= 0 and end > start:
        try:
            obj = json.loads(content[start:end + 1])
            if isinstance(obj, dict):
                return float(obj.get("score", 0.0)), str(obj.get("reason", ""))
        except (ValueError, TypeError):
            pass
    # ② 截断 JSON: 正则捞 score (reason 缺失无妨, 分数才是评测依据)
    m = _JUDGE_SCORE_RE.search(content)
    if m:
        try:
            return float(m.group(1)), "(reason 截断, 仅取 score)"
        except ValueError:
            return None
    return None


async def _default_judge(question: Question, answer: str, rubric: str):
    """默认裁判: 复用路由选渠道, 把 题目+答案+评分细则 发给 eval_judge_model.

    V6.23e 修正 (生产 14/144 题假 0 分):
    - max_tokens 256 → settings.eval_judge_max_tokens (默认 1024, 思考型裁判
      先思考再输出 JSON, 256 必截断在 reason 中间)
    - 空返回/解析失败重试 (settings.eval_judge_retry 次), 仍失败返回 None
      → grader 标 unavailable, 该子项不计入 (不把故障当 0 分拉低题目)

    返回: (score, reason) | None (裁判不可用)
    """
    from gateway.router import route_engine
    await route_engine._auto_refresh_if_stale()
    judge_model = settings.eval_judge_model
    judge_ch = route_engine.select_channel(
        judge_model,
        billing_priority=getattr(settings, "eval_billing_priority", None),
    )
    if judge_ch is None:
        return None  # 渠道不可用 → 裁判不可用 (不记 0)
    base_url = (judge_ch.get("api_base") or judge_ch.get("base_url") or "").strip()
    if not base_url or not _validate_target(base_url):
        return None
    upstream = judge_ch.get("_channel_model") or judge_model
    messages = [
        {"role": "system",
         "content": "你是模型评测裁判。根据评分细则严格打分，只输出 JSON：{\"score\": 0到1的小数, \"reason\": \"一句话理由\"}。"},
        {"role": "user", "content": f"【评分细则】\n{rubric}\n\n【题目】\n{question.prompt}\n\n【模型答案】\n{answer}"},
    ]
    max_tokens = int(getattr(settings, "eval_judge_max_tokens", 1024))
    retries = int(getattr(settings, "eval_judge_retry", 2))
    last_err = ""
    for attempt in range(retries + 1):
        data, err = await _call_upstream(base_url, judge_ch.get("api_key") or "",
                                         upstream, messages, max_tokens=max_tokens,
                                         timeout=settings.request_timeout)
        if err:
            last_err = err
        else:
            parsed = _parse_judge_json((data or {}).get("content") or "")
            if parsed is not None:
                score, reason = parsed
                return max(0.0, min(1.0, score)), reason
            last_err = "裁判输出无法解析"
        if attempt < retries:
            await asyncio.sleep(1.5 * (attempt + 1))  # 1.5s, 3s 退避
    logger.warning("裁判不可用 (重试 %d 次仍失败): %s", retries, last_err[:150])
    return None


# ============================================================ 主入口

def _registry_modality(model: str) -> Optional[str]:
    from gateway.router import route_engine
    reg = route_engine._registry_cache.get(model)
    return reg.modality if reg is not None else None


async def run_evaluation(
    model: str,
    judge=None,
    dims: Optional[set[str]] = None,
    bank_version: str = BANK_VERSION,
) -> EvalResult:
    """对单个模型跑一轮评测.

    Args:
        model: 规范模型名 (registry 里的 model_id), 不支持 tier: 组名 — 评测对象
               必须是具体模型, 组路由是"用哪个模型"的决策, 评测是"该模型值多少分"。
        judge: 可选裁判函数 judge(question, answer, rubric) -> (score, reason);
               缺省用 _default_judge (eval_judge_model)。
        dims: 只跑这些维度 (空/None = 全跑)。
    """
    from gateway.router import route_engine

    started = time.time()
    await route_engine._auto_refresh_if_stale()

    # 0) 渠道解析 — 一轮锁一个渠道, 保证可比
    modality = _registry_modality(model)
    probe_messages = None
    if modality == "multimodal":
        probe_messages = [{"role": "user", "content": [
            {"type": "text", "text": "ping"},
            {"type": "image_url", "image_url": {"url": _1PX_PNG}}]}]
    ch = route_engine.select_channel(
        model,
        messages=probe_messages,
        # V6.23j: 渠道三档优先级 订阅(已付)>免费>按量 — 成本已付的订阅渠道优先,
        # 免费共享池次之, 按量付费最后 (用户拍板 2026-12-05)。
        billing_priority=getattr(settings, "eval_billing_priority", None),
    )
    results: list[QuestionResult] = []
    if ch is None:
        logger.warning("评测 %s: 无可用渠道", model)
        return EvalResult(
            model=model, bank_version=bank_version, started_at=started,
            results=results, channel_error="无可用渠道 (目标模型未建价行或渠道不可用)",
            model_modality=modality)
    base_url = (ch.get("api_base") or ch.get("base_url") or "").strip()
    if not base_url or not _validate_target(base_url):
        return EvalResult(
            model=model, bank_version=bank_version, started_at=started,
            results=results, channel_error=f"渠道 base_url 非法: {base_url!r}",
            model_modality=modality)
    api_key = ch.get("api_key") or ""
    upstream = ch.get("_channel_model") or model
    channel_name = ch.get("name") or str(ch.get("channel_id"))

    # 并发度上限 + 模态不符的多模态题标 skipped (报告可见跳过原因, 不凭空消失)
    judge_fn = judge or _default_judge
    sem = asyncio.Semaphore(int(getattr(settings, "eval_concurrency", 2)))

    async def _one(q: Question) -> QuestionResult:
        async with sem:
            if q.requires_multimodal and modality != "multimodal":
                return QuestionResult(q, 0.0, "模型非多模态, 跳过", skipped=True)
            image_uri = build_image(q.image) if q.image else None
            messages = build_messages(q, image_uri)
            t0 = time.time()
            # V6.23: 单题 429 退避重试 (免费池限流通常是瞬时; 评测低频, 重试值得)
            # V6.23e: 空 content 也重试 (上游偶发空返回, i4_exact_token 实证
            # glm-5.4 两次评测一次正常一次空 → 0 分)。空/429 都算可重试故障。
            # V6.23l.1 (2026-12-06): 连接失败/超时也重试 — 生产实证 qwen3.5-4b
            # 评测 7/33 题 "调用失败: 连接失败" (siliconflow 瞬时), 不重试 →
            # errored 排除后重新归一化抬高总分 (0.9647→T0 建议, 21% 错误率刚好
            # 卡在强降档线 25% 下面)。连接类失败是典型供给瞬时故障, 与 429 同语义。
            retries = int(getattr(settings, "eval_retry_429", 0))
            data = None
            err = None
            for attempt in range(retries + 1):
                data, err = await _call_upstream(base_url, api_key, upstream, messages,
                                                 q.max_tokens, timeout=settings.request_timeout)
                if err:
                    _err_l = err.lower()
                    _transient = ("429" in err or "连接失败" in err
                                  or "timeout" in _err_l or "超时" in err)
                    if not _transient:
                        break  # 硬错误 (400 client_error 等) 不重试白等
                elif not (data or {}).get("content", "").strip():
                    err = "上游返回空 content"
                else:
                    break  # 成功且非空
                if attempt < retries:
                    await asyncio.sleep(2 ** attempt)  # 1s, 2s 退避
            latency = int((time.time() - t0) * 1000)
            if err:
                return QuestionResult(q, 0.0, f"调用失败: {err}",
                                      latency_ms=latency, errored=True)
            content = data["content"]
            verdict = await grade_question(q, content, judge_fn=judge_fn)
            # V6.23e: 全子项不可用 (如唯一 grader 是 llm_judge 且裁判故障) →
            # 题目无法评分, 标 errored 让维度计算排除 (不记 0 分拉低维度)。
            if verdict.unavailable:
                return QuestionResult(q, 0.0, verdict.detail,
                                      latency_ms=latency, errored=True)
            return QuestionResult(
                q, verdict.score, verdict.detail,
                latency_ms=latency,
                prompt_tokens=data.get("prompt_tokens"),
                completion_tokens=data.get("completion_tokens"))

    # 过滤题目: 只按维度过滤; 模态不符的多模态题保留并标 skipped (报告里可见"被跳过",
    # 而不是凭空消失 — 与上一版"直接剔除"的区别是看板/报告能看到跳过原因)
    todo = [q for q in QUESTIONS if dims is None or q.dimension in dims]

    results = list(await asyncio.gather(*(_one(q) for q in todo)))
    errors = sum(1 for r in results if r.errored)

    return EvalResult(
        model=model, bank_version=bank_version, started_at=started,
        results=results, channel_name=channel_name, upstream_model=upstream,
        channel_error="", model_modality=modality, errors=errors,
    )