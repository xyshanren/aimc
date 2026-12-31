"""SenseNova Decision (systemone) 直通端点

背景 (2026-12-31, transcript-corpus/sensenova-decision-plan.md §2.2):
- sensenova-decision 是独立协议: POST /sensenova-decision/v1/systemone
  (非 OpenAI chat 格式), 走独立渠道行 sensenova_decision (provider=sensenova,
  复用同一批 tokenplan 账号), 不进任何 tier:/scene: 组。
- 暴露给调用方: POST /v1/systemone (别名 POST /v1/decisions)。
- 鉴权沿用 middleware 的 api_keys (含 key 组白名单门禁, 同 /v1/chat/completions)。
- 网关负责: 请求校验 (四种题型 / 图片限制)、自动补 SenseNova-Danger-Zone-Images 头、
  转发/换账号/冷却 (复用 error_classifier + cooldown)、usage_logs 计量
  (cost_estimate=0, tokenplan 积分池)、transcript_log_enabled 时落 request_transcripts。

设计 (对齐 gateway/embeddings.py 直通模式):
- 单渠道多账号直连: 只选 name=sensenova_decision 的 cache 条目, 账号按 priority
  降序 + 最久未用优先轮换; 429/5xx/网络错误换下一账号, 4xx 客户端错误不冷却不换道。
- 请求校验前置: 不合法请求直接 400, 不打上游 (省 tokenplan 积分 + 错误明确)。
  校验规则按 2026-12-31 上游直探校准 (见 sensenova_decision_probe*.py):
  - state 必填 (缺 → 上游 422); choice criteria 须为 dict (数组形态上游 422);
    score criteria 2–10 档数组; noul criteria.true/false 须成对非空 (缺一上游 400);
    box 须恰好 1 张图; temporal_grounding 云端不支持 (上游 400 Invalid request)。
- 上游错误体原样透传 (400 {"detail": {...}} / 422 {"detail": [...]})。
- 图片上传支持两种: JSON assets.<id>.data_base64 (无 data URL 前缀) 与
  multipart/form-data (request 字段 + 文件字段; stdlib email 解析, 生产 venv
  无 python-multipart 依赖)。
"""

import asyncio
import base64
import json
import logging
import time
from email.parser import BytesParser
from email import policy as email_policy
from typing import Optional

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from config import settings
from gateway.embeddings import _validate_upstream_url
from gateway.proxy import (
    _log_task_result,
    _resolve_effective_base_url,
    _spawn,
    _write_usage_log,
    _write_transcript_log,
)
from gateway.router import route_engine

logger = logging.getLogger(__name__)

router = APIRouter()

DECISION_MODEL_ID = "sensenova-decision"
DECISION_CHANNEL_NAME = "sensenova_decision"
UPSTREAM_PATH = "/systemone"
DANGER_ZONE_HEADER = "SenseNova-Danger-Zone-Images"

MAX_BODY_BYTES = 32 * 1024 * 1024   # 整个请求体上限 32 MiB (含 base64)
MAX_IMAGE_BYTES = 16 * 1024 * 1024  # 单张图片上限 16 MiB
MAX_ASSETS = 4
ALLOWED_TYPES = ("choice", "score", "noul", "box")
ALLOWED_IMAGE_FORMATS = ("png", "jpg", "jpeg")
_RETRYABLE_STATUS = (429, 500, 502, 503, 504, 529)


def _error(message: str, status: int, err_type: str = "invalid_request_error",
           code: Optional[str] = None) -> JSONResponse:
    content = {"error": {"message": message, "type": err_type}}
    if code:
        content["error"]["code"] = code
    return JSONResponse(status_code=status, content=content)


def _is_non_empty(value) -> bool:
    """criteria.true/false 的"非空"判定: None / "" / {} / [] 视为空"""
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (dict, list, tuple)):
        return len(value) > 0
    return True


def _validate_asset(asset_id: str, asset, files_meta: Optional[dict]) -> Optional[str]:
    """单张图片校验 (JSON data_base64 / multipart part 两形态)"""
    if not isinstance(asset, dict):
        return f"assets.{asset_id} must be an object"
    if asset.get("type") not in (None, "image"):
        return f"assets.{asset_id}.type must be 'image', got {asset.get('type')!r}"
    fmt = asset.get("format")
    if fmt is not None:
        if not isinstance(fmt, str) or fmt.lower() not in ALLOWED_IMAGE_FORMATS:
            return f"assets.{asset_id}.format must be png/jpg/jpeg, got {fmt!r}"
    part = asset.get("part")
    data_b64 = asset.get("data_base64")
    has_part = isinstance(part, str) and bool(part.strip())
    has_b64 = isinstance(data_b64, str) and bool(data_b64)
    if not has_part and not has_b64:
        return (
            f"assets.{asset_id} requires data_base64 (JSON upload) "
            "or part (multipart upload)"
        )
    if files_meta is not None and has_part:
        if part not in files_meta:
            return (
                f"assets.{asset_id}.part={part!r} has no matching uploaded file field"
            )
        if files_meta[part] > MAX_IMAGE_BYTES:
            return (
                f"assets.{asset_id} ({part}) exceeds 16 MiB "
                f"({files_meta[part]} bytes)"
            )
        return None
    if has_b64:
        if fmt is None:
            return f"assets.{asset_id}.format is required when using data_base64"
        if data_b64.startswith("data:"):
            return (
                f"assets.{asset_id}.data_base64 must not include a data: URL prefix"
            )
        cleaned = "".join(data_b64.split())
        try:
            decoded = base64.b64decode(cleaned, validate=True)
        except Exception:
            return f"assets.{asset_id}.data_base64 is not valid base64"
        if len(decoded) > MAX_IMAGE_BYTES:
            return f"assets.{asset_id} exceeds 16 MiB ({len(decoded)} bytes)"
        return None
    return None


def validate_request(payload: dict, files_meta: Optional[dict] = None) -> Optional[str]:
    """校验 systemone 请求体 (按 2026-12-31 上游直探校准的规则)。

    返回 None = 合法; 返回字符串 = 拒绝原因 (调用方转 400)。
    files_meta: multipart 形态下 {文件字段名: 字节数}; JSON 形态传 None。
    """
    if not isinstance(payload, dict):
        return "request body must be a JSON object"
    model = payload.get("model")
    if model not in (None, "", DECISION_MODEL_ID):
        return (
            f"unsupported model {model!r}: only '{DECISION_MODEL_ID}' "
            "is supported on this endpoint"
        )
    if "state" not in payload or payload.get("state") is None:
        return "state is required"
    if not isinstance(payload["state"], (str, dict, list)):
        return "state must be a string, object or array"

    questions = payload.get("questions")
    if not isinstance(questions, dict) or not questions:
        return "questions must be a non-empty object"

    assets = payload.get("assets")
    n_assets = 0
    if assets is not None:
        if not isinstance(assets, dict) or not assets:
            return "assets must be a non-empty object"
        n_assets = len(assets)
        if n_assets > MAX_ASSETS:
            return f"assets supports 1-{MAX_ASSETS} images, got {n_assets}"
        for asset_id, asset in assets.items():
            err = _validate_asset(str(asset_id), asset, files_meta)
            if err:
                return err

    has_box = False
    for name, q in questions.items():
        if not isinstance(name, str) or not name:
            return "question name must be a non-empty string"
        if not isinstance(q, dict):
            return f"questions.{name} must be an object"
        qtype = q.get("type")
        if qtype not in ALLOWED_TYPES:
            if qtype == "temporal_grounding":
                return (
                    f"questions.{name}.type 'temporal_grounding' is not supported "
                    "by the cloud API (video input is not supported)"
                )
            return (
                f"questions.{name}.type must be one of choice/score/noul/box, "
                f"got {qtype!r}"
            )
        instr = q.get("instructions")
        if instr is not None and not isinstance(instr, (str, dict, list)):
            return (
                f"questions.{name}.instructions must be a string, object, "
                "array or null"
            )
        criteria = q.get("criteria")
        if qtype == "choice":
            if criteria is None:
                return f"questions.{name}.criteria is required for choice"
            if not isinstance(criteria, dict):
                return (
                    f"questions.{name}.criteria must be an object "
                    "{option: condition} for choice"
                )
            if not (2 <= len(criteria) <= 255):
                return (
                    f"questions.{name}.criteria (choice) must have 2-255 options, "
                    f"got {len(criteria)}"
                )
            for opt, cond in criteria.items():
                if not isinstance(opt, str) or not opt:
                    return f"questions.{name}.criteria option name must be non-empty"
                if cond is not None and not isinstance(cond, (str, dict, list)):
                    return (
                        f"questions.{name}.criteria.{opt} must be a string, "
                        "object, array or null"
                    )
        elif qtype == "score":
            if criteria is None:
                return f"questions.{name}.criteria is required for score"
            if not isinstance(criteria, list):
                return (
                    f"questions.{name}.criteria must be an array of 2-10 level "
                    "descriptions for score"
                )
            if not (2 <= len(criteria) <= 10):
                return (
                    f"questions.{name}.criteria (score) must have 2-10 levels, "
                    f"got {len(criteria)}"
                )
            for level in criteria:
                if not isinstance(level, str):
                    return f"questions.{name}.criteria levels must be strings"
        elif qtype == "noul":
            if criteria is not None:
                if not isinstance(criteria, dict):
                    return (
                        f"questions.{name}.criteria must be an object "
                        "{true: ..., false: ...} for noul"
                    )
                if not _is_non_empty(criteria.get("true")) \
                        or not _is_non_empty(criteria.get("false")):
                    return (
                        f"questions.{name}.criteria.true and .false must both be "
                        "provided and non-empty for noul"
                    )
        elif qtype == "box":
            has_box = True

    if has_box and n_assets != 1:
        return f"box questions require exactly 1 image in assets, got {n_assets}"
    return None


def needs_danger_zone_header(payload: dict) -> bool:
    """含 assets 或 box 问题时须带 SenseNova-Danger-Zone-Images: true (上游实测必需)"""
    if payload.get("assets"):
        return True
    questions = payload.get("questions")
    if isinstance(questions, dict):
        for q in questions.values():
            if isinstance(q, dict) and q.get("type") == "box":
                return True
    return False


async def _read_body_limited(request: Request, max_bytes: int):
    """带大小上限读请求体: 返回 (bytes, None) 或 (None, 413 响应)"""
    cl = request.headers.get("content-length")
    if cl:
        try:
            if int(cl) > max_bytes:
                return None, _error(
                    f"request body exceeds {max_bytes} bytes",
                    413, "invalid_request_error", code="payload_too_large",
                )
        except ValueError:
            pass
    chunks = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            return None, _error(
                f"request body exceeds {max_bytes} bytes",
                413, "invalid_request_error", code="payload_too_large",
            )
        chunks.append(chunk)
    return b"".join(chunks), None


def _parse_multipart_body(raw: bytes, content_type: str):
    """解析 multipart/form-data (stdlib email 解析, 零新依赖)。

    生产 venv 无 python-multipart, 故不用 Starlette request.form()。
    返回 (payload, file_parts, files_meta, error_response):
      payload:     request 字段的 JSON (dict)
      file_parts:  [(字段名, filename, bytes, content_type)] — 按原始顺序
      files_meta:  {字段名: 字节数} — 供 validate_request 校验
    """
    msg = BytesParser(policy=email_policy.compat32).parsebytes(
        b"Content-Type: " + content_type.encode("utf-8", "replace")
        + b"\r\nMIME-Version: 1.0\r\n\r\n" + raw
    )
    if not msg.is_multipart():
        return None, None, None, _error("Invalid multipart body", 400)

    request_text = None
    file_parts = []
    files_meta = {}
    for part in msg.get_payload():
        name = part.get_param("name", header="content-disposition")
        if not name:
            continue
        data = part.get_payload(decode=True)
        if data is None:
            data = b""
        filename = part.get_filename()
        if name == "request" and filename is None:
            request_text = data.decode("utf-8", "replace")
        elif filename is not None:
            files_meta[name] = len(data)
            file_parts.append(
                (name, filename, data, part.get_content_type() or "application/octet-stream")
            )
        # 其余文本字段 (文档未定义) 忽略
    if request_text is None:
        return None, None, None, _error(
            "multipart form requires a 'request' field", 400
        )
    try:
        payload = json.loads(request_text)
    except json.JSONDecodeError:
        return None, None, None, _error("'request' field is not valid JSON", 400)
    if not isinstance(payload, dict):
        return None, None, None, _error("'request' field must be a JSON object", 400)
    return payload, file_parts, files_meta, None


def _candidate_channels() -> list[dict]:
    """可用 sensenova_decision 账号 (priority 降序, 同 priority 最久未用优先)"""
    from gateway.cooldown import cooldown_manager

    channels = []
    for ch in route_engine._channels_cache:
        if ch.get("name") != DECISION_CHANNEL_NAME:
            continue
        if not ch.get("api_key"):
            continue
        aid = ch.get("account_id")
        if cooldown_manager.is_in_cooldown(aid) or cooldown_manager.is_manual_disabled(aid):
            continue
        channels.append(ch)
    channels.sort(key=lambda c: (
        -(c.get("priority") or 0),
        route_engine._account_last_used.get(c.get("account_id"), 0.0),
    ))
    return channels


def _mark_failure(channel: dict, error_info) -> None:
    """cooldown_manager.mark_failure + 兄弟账号同步 (与 proxy._update_cooldown 同款)"""
    from gateway.cooldown import cooldown_manager

    try:
        siblings = route_engine.sibling_account_ids(
            channel.get("id"), channel.get("account_id")
        )
    except Exception:
        siblings = []
    try:
        cooldown_manager.mark_failure(
            channel["account_id"], error_info=error_info,
            sibling_account_ids=siblings, model=None,
        )
    except Exception as e:
        logger.warning(
            "systemone 冷却标记失败 (非致命): channel=%s account=%s err=%r",
            channel.get("name"), channel.get("account_id"), e,
        )


def _schedule_usage_log(channel: dict, resp: httpx.Response, latency_ms: int,
                        caller_id, caller_key_id) -> None:
    """fire-and-forget 用量记录: model=sensenova-decision, cost_estimate=0 (tokenplan)"""
    try:
        try:
            data = resp.json()
        except Exception:
            data = {}
        usage = data.get("usage") if isinstance(data, dict) else None
        if not isinstance(usage, dict):
            usage = {}
        try:
            input_tokens = int(usage.get("input_tokens") or 0)
        except (TypeError, ValueError):
            input_tokens = 0
        try:
            output_tokens = int(usage.get("output_tokens") or 0)
        except (TypeError, ValueError):
            output_tokens = 0
        error_msg = error_type = error_code = None
        needs_human = False
        if resp.status_code >= 400:
            from gateway.error_classifier import classify
            info = classify(resp.status_code, resp.text, None)
            error_msg = info.error_msg
            error_type = info.category.value
            error_code = info.error_code
            needs_human = info.needs_human
        task = _spawn(_write_usage_log(
            channel_id=channel.get("id"),
            account_id=channel.get("account_id"),
            model=DECISION_MODEL_ID,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            status_code=resp.status_code,
            latency_ms=latency_ms,
            caller_id=caller_id,
            caller_key_id=caller_key_id,
            cost_estimate=0.0,
            list_cost_estimate=None,
            error_msg=error_msg,
            error_type=error_type,
            error_code=error_code,
            needs_human=needs_human,
        ))
        task.add_done_callback(_log_task_result)
    except Exception as e:
        logger.warning("systemone 用量记录调度失败 (非致命): %r", e)


def _schedule_transcript_log(channel: dict, payload: dict,
                             file_parts: Optional[list], resp: httpx.Response,
                             caller_id, caller_key_id) -> None:
    """transcript_log_enabled 时落 request_transcripts (非 chat, 不走 digest)"""
    if not getattr(settings, "transcript_log_enabled", False):
        return
    try:
        cap = int(getattr(settings, "transcript_log_max_body", 50000) or 50000)
        req_text = json.dumps(payload, ensure_ascii=False)
        if file_parts:
            parts_desc = ", ".join(f"{p[0]}={p[1]}({len(p[2])}B)" for p in file_parts)
            req_text += f"  [multipart files: {parts_desc}]"
        try:
            resp_text = resp.text
        except Exception:
            resp_text = ""
        task = _spawn(_write_transcript_log(
            channel_id=channel.get("id"),
            model=DECISION_MODEL_ID,
            request_body=req_text[:cap],
            response_body=resp_text[:cap],
            status_code=resp.status_code,
            caller_id=caller_id,
            caller_key_id=caller_key_id,
        ))
        task.add_done_callback(_log_task_result)
    except Exception as e:
        logger.warning("systemone 转录日志调度失败 (非致命): %r", e)


async def _forward_one(channel: dict, payload: dict, file_parts: Optional[list],
                       danger_zone: bool = False):
    """转发到上游 /systemone。返回 (httpx.Response, None) 或 (None, (异常, error_response))"""
    base_url = _resolve_effective_base_url(channel)
    target_url = f"{base_url.rstrip('/')}{UPSTREAM_PATH}"
    if not _validate_upstream_url(target_url):
        return None, (None, _error(f"Invalid upstream URL: {target_url}", 500, "api_error"))

    headers = {"Authorization": f"Bearer {channel['api_key']}"}
    if danger_zone:
        headers[DANGER_ZONE_HEADER] = "true"
    timeout = httpx.Timeout(settings.request_timeout, connect=10.0)
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            if file_parts is not None:
                files = [
                    ("request", (
                        None,
                        json.dumps(payload, ensure_ascii=False),
                        "application/json",
                    )),
                ]
                for name, filename, data, ctype in file_parts:
                    files.append((name, (filename, data, ctype)))
                resp = await client.post(target_url, headers=headers, files=files)
            else:
                headers["Content-Type"] = "application/json"
                resp = await client.post(target_url, headers=headers, json=payload)
        return resp, None
    except httpx.TimeoutException as e:
        return None, (e, _error("Upstream timeout", 504, "timeout"))
    except httpx.ConnectError as e:
        return None, (e, _error("Cannot connect to upstream", 502, "api_error"))
    except httpx.HTTPError as e:
        return None, (e, _error(f"Upstream request failed: {e}", 502, "api_error"))


def _build_response(resp: httpx.Response, channel: dict) -> Response:
    """上游响应透传 + X-AIMC-* 诊断头 (不复制上游 content-length)"""
    return Response(
        status_code=resp.status_code,
        content=resp.content,
        media_type=resp.headers.get("content-type", "application/json"),
        headers={
            "X-AIMC-Actual-Model": DECISION_MODEL_ID,
            "X-AIMC-Actual-Channel": channel.get("name", ""),
        },
    )


async def _execute(payload: dict, file_parts: Optional[list],
                   caller_id, caller_key_id):
    """账号轮换 + 冷却 + 计量: 返回上游透传响应 (或网络错误合成响应)"""
    from gateway.cooldown import cooldown_manager
    from gateway.error_classifier import classify

    candidates = _candidate_channels()
    if not candidates:
        return _error(
            f"No available channel for model: {DECISION_MODEL_ID}",
            503, "service_unavailable",
        )

    last_resp: Optional[httpx.Response] = None
    last_resp_channel: Optional[dict] = None
    last_err_resp = None
    danger_zone = needs_danger_zone_header(payload)
    for ch in candidates:
        ch = dict(ch)  # V4.9.7: 浅拷贝隔离 per-request 字段
        t0 = time.monotonic()
        resp, err = await _forward_one(ch, payload, file_parts, danger_zone)
        latency_ms = int((time.monotonic() - t0) * 1000)
        if err is not None:
            exc, err_resp = err
            last_err_resp = err_resp
            if exc is not None:
                _mark_failure(ch, classify(0, None, exc))
            continue

        if resp.status_code < 400:
            cooldown_manager.mark_success(ch["account_id"])
            route_engine._account_last_used[ch["account_id"]] = time.time()
            _schedule_usage_log(ch, resp, latency_ms, caller_id, caller_key_id)
            _schedule_transcript_log(ch, payload, file_parts, resp,
                                     caller_id, caller_key_id)
            return _build_response(resp, ch)

        if resp.status_code in _RETRYABLE_STATUS:
            try:
                resp_body = resp.text
            except Exception:
                resp_body = None
            _mark_failure(ch, classify(resp.status_code, resp_body, None))
            _schedule_usage_log(ch, resp, latency_ms, caller_id, caller_key_id)
            last_resp, last_resp_channel = resp, ch
            continue

        # 4xx 客户端错误: 不冷却 / 不换道, 原样透传
        _schedule_usage_log(ch, resp, latency_ms, caller_id, caller_key_id)
        _schedule_transcript_log(ch, payload, file_parts, resp,
                                 caller_id, caller_key_id)
        return _build_response(resp, ch)

    if last_resp is not None:
        # 可重试失败已试完所有账号: 回放最后一次上游响应 (保留真因; 计量已逐跳记录)
        return _build_response(last_resp, last_resp_channel)
    if last_err_resp is not None:
        return last_err_resp
    return _error(
        f"All upstream accounts failed for model: {DECISION_MODEL_ID}",
        503, "service_unavailable",
    )


async def _handle(request: Request):
    """POST /v1/systemone 与 /v1/decisions 共用处理"""
    raw, err = await _read_body_limited(request, MAX_BODY_BYTES)
    if err is not None:
        return err

    content_type = (request.headers.get("content-type") or "").lower()
    file_parts = None
    if content_type.startswith("multipart/form-data"):
        payload, file_parts, files_meta, err = _parse_multipart_body(raw, content_type)
        if err is not None:
            return err
    elif content_type.startswith("application/json") or content_type == "":
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return _error("Invalid JSON body", 400)
        if not isinstance(payload, dict):
            return _error("Invalid JSON body", 400)
        files_meta = None
    else:
        return _error(
            f"Unsupported Content-Type: {content_type}",
            415, "invalid_request_error", code="unsupported_media_type",
        )

    # model 缺省补全 (与上游文档一致: 本端点固定 sensenova-decision)
    if not payload.get("model"):
        payload["model"] = DECISION_MODEL_ID

    err_msg = validate_request(payload, files_meta=files_meta)
    if err_msg:
        return _error(err_msg, 400)

    # V6.11: key 级组白名单门禁 (与 /v1/chat/completions 同语义; allowed_groups 空=不限)
    from gateway.routes import check_key_group_allowed
    deny_reason = check_key_group_allowed(
        DECISION_MODEL_ID,
        getattr(request.state, "caller_allowed_groups", None),
        route_engine,
    )
    if deny_reason:
        logger.info(
            "systemone key 组门禁拒绝: key_id=%s (%s)",
            getattr(request.state, "caller_key_id", None), deny_reason,
        )
        return _error(deny_reason, 403, "permission_error", code="key_group_not_allowed")

    await route_engine._auto_refresh_if_stale()
    caller_id = getattr(request.state, "caller_id", None)
    caller_key_id = getattr(request.state, "caller_key_id", None)
    return await _execute(payload, file_parts, caller_id, caller_key_id)


@router.post("/v1/systemone")
async def systemone(request: Request):
    """SenseNova Decision 决策端点 (choice/score/noul/box)"""
    return await _handle(request)


@router.post("/v1/decisions")
async def decisions(request: Request):
    """POST /v1/systemone 的别名"""
    return await _handle(request)
