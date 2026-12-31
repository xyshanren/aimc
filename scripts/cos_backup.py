#!/usr/bin/env python3
"""COS 备份上传 / 清理 (2026-12-31, 备份管理)

把 DB 备份 (aimc.db / scheduler_jobs.db 的 .db.gz) 上传到腾讯云 COS 离机备份前缀,
并按保留天数清理 COS 上的旧备份 —— 本地只留最近 2 份 (backup_db.sh KEEP=2)。

纯标准库实现 (COS v5 请求签名, HMAC-SHA1), 不引入第三方 SDK。

配置 (环境变量, 或 --env-file 指定的 .env 文件):
  AIMC_COS_BUCKET          桶名, 如 ko-1256867855
  AIMC_COS_REGION          地域, 如 ap-guangzhou
  AIMC_COS_SECRET_ID       腾讯云 SecretId
  AIMC_COS_SECRET_KEY      腾讯云 SecretKey
  AIMC_COS_BACKUP_PREFIX   对象前缀 (默认 aimc-bp/)

用法:
  python scripts/cos_backup.py put --env-file /opt/aimc/.env --file backups/aimc_db_X.db.gz --key aimc-bp/aimc_db_X.db.gz
  python scripts/cos_backup.py ls  --env-file /opt/aimc/.env --prefix aimc-bp/
  python scripts/cos_backup.py prune --env-file /opt/aimc/.env --prefix aimc-bp/ --keep-days 30
  python scripts/cos_backup.py sync --env-file /opt/aimc/.env --dir backups --prefix aimc-bp/ \
      --patterns "aimc_db_*.db.gz,scheduler_jobs_*.db.gz" --keep-days 30
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import os
import re
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
from http.client import HTTPSConnection
from pathlib import Path

DEFAULT_PREFIX = "aimc-bp/"
_TS_RE = re.compile(r"_(\d{8})_(\d{6})")
_ENV_KEYS = ("AIMC_COS_BUCKET", "AIMC_COS_REGION", "AIMC_COS_SECRET_ID",
             "AIMC_COS_SECRET_KEY", "AIMC_COS_BACKUP_PREFIX")
_XML_MAX_BYTES = 4 * 1024 * 1024


def _safe_parse_xml(data: bytes):
    """拒绝 DTD/ENTITY (实体扩展攻击面) 并限制响应大小后再解析"""
    if len(data) > _XML_MAX_BYTES:
        raise SystemExit("[FAIL] COS 列表响应过大, 拒绝解析")
    head = data[:4096].lower()
    if b"<!doctype" in head or b"<!entity" in head:
        raise SystemExit("[FAIL] COS 列表响应含 DTD/ENTITY, 拒绝解析")
    return ET.fromstring(data)


def _load_env(env_file: str | None) -> dict:
    """读 .env 里的 AIMC_COS_* 键 (不打印值); 环境变量优先"""
    env = {}
    if env_file:
        p = Path(env_file)
        if p.exists():
            for line in p.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                if k in _ENV_KEYS:
                    env[k] = v.strip().strip('"').strip("'")
    for k in _ENV_KEYS:
        if os.environ.get(k):
            env[k] = os.environ[k]
    return env


def _cfg(env: dict) -> dict:
    missing = [k for k in ("AIMC_COS_BUCKET", "AIMC_COS_REGION",
                           "AIMC_COS_SECRET_ID", "AIMC_COS_SECRET_KEY")
               if not env.get(k)]
    if missing:
        raise SystemExit(f"[FAIL] 缺少 COS 配置: {', '.join(missing)}")
    prefix = env.get("AIMC_COS_BACKUP_PREFIX") or DEFAULT_PREFIX
    if not prefix.endswith("/"):
        prefix += "/"
    return {
        "bucket": env["AIMC_COS_BUCKET"],
        "region": env["AIMC_COS_REGION"],
        "host": f"{env['AIMC_COS_BUCKET']}.cos.{env['AIMC_COS_REGION']}.myqcloud.com",
        "secret_id": env["AIMC_COS_SECRET_ID"],
        "secret_key": env["AIMC_COS_SECRET_KEY"],
        "prefix": prefix,
    }


def _quote(s: str) -> str:
    return urllib.parse.quote(str(s), safe="-_.~")


def _path_of(key: str) -> str:
    """对象 key → 请求路径 (保留 '/' 分隔)"""
    return "/" + urllib.parse.quote(key, safe="/-_.~")


def build_auth(cfg: dict, method: str, path: str, query: dict | None = None,
               headers: dict | None = None, now: int | None = None) -> dict:
    """构造 COS v5 签名头 (q-sign-algorithm=sha1)。返回应附加的请求头 dict。"""
    now = int(now if now is not None else time.time())
    key_time = f"{now};{now + 600}"
    sign_key = hmac.new(cfg["secret_key"].encode(), key_time.encode(),
                        hashlib.sha1).hexdigest()

    hdrs = {"host": cfg["host"]}
    for k, v in (headers or {}).items():
        hdrs[k.lower()] = str(v)
    header_names = sorted(hdrs.keys())
    http_headers = "&".join(f"{k}={_quote(hdrs[k])}" for k in header_names)

    q = {}
    for k, v in (query or {}).items():
        q[k.lower()] = str(v)
    param_names = sorted(q.keys())
    url_params = "&".join(f"{k}={_quote(q[k])}" for k in param_names)

    http_string = f"{method.lower()}\n{path}\n{url_params}\n{http_headers}\n"
    string_to_sign = (f"sha1\n{key_time}\n"
                      f"{hashlib.sha1(http_string.encode()).hexdigest()}\n")
    signature = hmac.new(sign_key.encode(), string_to_sign.encode(),
                         hashlib.sha1).hexdigest()
    auth = (
        f"q-sign-algorithm=sha1&q-ak={cfg['secret_id']}"
        f"&q-sign-time={key_time}&q-key-time={key_time}"
        f"&q-header-list={';'.join(header_names)}"
        f"&q-url-param-list={';'.join(param_names)}"
        f"&q-signature={signature}"
    )
    return {"Authorization": auth, **{k: v for k, v in (headers or {}).items()}}


def _request(cfg: dict, method: str, path: str, query: dict | None = None,
             headers: dict | None = None, body: bytes | None = None,
             timeout: int = 120):
    hdrs = build_auth(cfg, method, path, query, headers)
    url = path
    if query:
        url += "?" + urllib.parse.urlencode(query)
    conn = HTTPSConnection(cfg["host"], 443, timeout=timeout)
    try:
        conn.request(method, url, body=body, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, data
    finally:
        conn.close()


def put_file(cfg: dict, file_path: str, key: str) -> bool:
    """上传单个文件到 COS。成功返回 True"""
    p = Path(file_path)
    if not p.exists():
        print(f"[FAIL] 文件不存在: {p}")
        return False
    data = p.read_bytes()
    headers = {
        "content-length": str(len(data)),
        "content-type": "application/octet-stream",
    }
    status, body = _request(cfg, "PUT", _path_of(key), headers=headers, body=data)
    if status in (200, 201):
        print(f"[OK] COS 上传 {key} ({len(data)} bytes)")
        return True
    print(f"[FAIL] COS 上传失败 {key}: HTTP {status} {body[:200]!r}")
    return False


def list_objects(cfg: dict, prefix: str) -> list[dict]:
    """列出前缀下全部对象 (分页) → [{key, size, last_modified}]"""
    out: list[dict] = []
    marker = ""
    for _ in range(200):  # 最多 200 页 (每页 1000) 防死循环
        query = {"prefix": prefix, "max-keys": "1000"}
        if marker:
            query["marker"] = marker
        status, body = _request(cfg, "GET", "/", query=query)
        if status != 200:
            raise SystemExit(f"[FAIL] COS 列举失败: HTTP {status} {body[:200]!r}")
        root = _safe_parse_xml(body)
        ns = ""
        if root.tag.startswith("{"):
            ns = root.tag.split("}")[0] + "}"
        contents = root.findall(f"{ns}Contents") if ns else root.findall("Contents")
        for c in contents:
            def _t(tag):
                el = c.find(f"{ns}{tag}") if ns else c.find(tag)
                return el.text if el is not None and el.text else ""
            out.append({
                "key": _t("Key"),
                "size": int(_t("Size") or 0),
                "last_modified": _t("LastModified"),
            })
        truncated = root.find(f"{ns}IsTruncated") if ns else root.find("IsTruncated")
        if truncated is None or (truncated.text or "").lower() != "true":
            break
        next_marker = root.find(f"{ns}NextMarker") if ns else root.find("NextMarker")
        marker = (next_marker.text if next_marker is not None and next_marker.text else "")
        if not marker:
            break
    return out


def delete_object(cfg: dict, key: str) -> bool:
    status, body = _request(cfg, "DELETE", _path_of(key))
    if status in (200, 204):
        print(f"[OK] COS 删除 {key}")
        return True
    print(f"[FAIL] COS 删除失败 {key}: HTTP {status} {body[:200]!r}")
    return False


def key_ts(key: str) -> float | None:
    """从对象名解析时间戳 (YYYYMMDD_HHMMSS, 本地时间); 解析不到返回 None"""
    m = _TS_RE.search(key)
    if not m:
        return None
    try:
        return time.mktime(time.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S"))
    except (ValueError, OverflowError):
        return None


def plan_prune(objs: list[dict], keep_days: int, now: float | None = None) -> list[str]:
    """返回应删除的对象 key: 超过 keep_days 的旧备份 (最新一份永不删)"""
    now = now if now is not None else time.time()
    cutoff = now - keep_days * 86400
    ts_objs = [(o, key_ts(o["key"])) for o in objs]
    ts_objs = [(o, t) for o, t in ts_objs if t is not None]
    if not ts_objs:
        return []
    newest = max(ts_objs, key=lambda x: x[1])[0]["key"]
    return [o["key"] for o, t in ts_objs if t < cutoff and o["key"] != newest]


def prune(cfg: dict, prefix: str, keep_days: int, dry_run: bool = False) -> int:
    objs = list_objects(cfg, prefix)
    doomed = plan_prune(objs, keep_days)
    if not doomed:
        print(f"[OK] COS 无需清理 (前缀 {prefix}, {len(objs)} 个对象, 保留 {keep_days} 天)")
        return 0
    for k in doomed:
        if dry_run:
            print(f"[DRY] 将删除 {k}")
        else:
            delete_object(cfg, k)
    print(f"[OK] COS 清理完成: 删除 {len(doomed)} 个, 保留 {len(objs) - len(doomed)} 个")
    return len(doomed)


def cmd_sync(args) -> int:
    """把目录下匹配 patterns 的备份文件上传到 COS (已存在且同大小则跳过), 再按保留天数清理"""
    cfg = _cfg(_load_env(args.env_file))
    d = Path(args.dir)
    prefix = args.prefix or cfg["prefix"]
    if not prefix.endswith("/"):
        prefix += "/"
    patterns = [p.strip() for p in args.patterns.split(",") if p.strip()]
    files = []
    for pat in patterns:
        files.extend(sorted(d.glob(pat)))
    if not files:
        print(f"[WARN] {d} 下无匹配 {patterns} 的文件")
        return 0
    existing = {o["key"]: o["size"] for o in list_objects(cfg, prefix)}
    uploaded = 0
    for f in files:
        key = prefix + f.name
        size = f.stat().st_size
        if existing.get(key) == size:
            continue
        if put_file(cfg, str(f), key):
            uploaded += 1
    print(f"[OK] COS 同步完成: {uploaded} 个新上传 / {len(files)} 个本地文件")
    if args.keep_days > 0:
        prune(cfg, prefix, args.keep_days)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("put")
    p.add_argument("--env-file", default=None)
    p.add_argument("--file", required=True)
    p.add_argument("--key", required=True)

    l = sub.add_parser("ls")
    l.add_argument("--env-file", default=None)
    l.add_argument("--prefix", default=None)

    pr = sub.add_parser("prune")
    pr.add_argument("--env-file", default=None)
    pr.add_argument("--prefix", default=None)
    pr.add_argument("--keep-days", type=int, default=30)
    pr.add_argument("--dry-run", action="store_true")

    sy = sub.add_parser("sync")
    sy.add_argument("--env-file", default=None)
    sy.add_argument("--dir", required=True)
    sy.add_argument("--prefix", default=None)
    sy.add_argument("--patterns", default="aimc_db_*.db.gz,scheduler_jobs_*.db.gz")
    sy.add_argument("--keep-days", type=int, default=30)

    args = ap.parse_args()
    env = _load_env(args.env_file)
    cfg = _cfg(env)

    if args.cmd == "put":
        return 0 if put_file(cfg, args.file, args.key) else 1
    if args.cmd == "ls":
        for o in list_objects(cfg, args.prefix or cfg["prefix"]):
            print(f"{o['last_modified']}  {o['size']:>12}  {o['key']}")
        return 0
    if args.cmd == "prune":
        prune(cfg, args.prefix or cfg["prefix"], args.keep_days, args.dry_run)
        return 0
    if args.cmd == "sync":
        return cmd_sync(args)
    return 1


if __name__ == "__main__":
    sys.exit(main())
