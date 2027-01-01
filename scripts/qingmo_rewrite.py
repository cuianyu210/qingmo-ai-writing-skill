#!/usr/bin/env python3
"""Qingmo Writer (作家 Skill) CLI client.

Implements the Qingmo Novel/Document Rewrite API v1 protocol:
  - GET  /usage
  - GET  /engines
  - POST /rewrite-quotes
  - POST /rewrites          (with Idempotency-Key UUID v4)
  - GET  /rewrites/{id}
  - GET  /rewrites/{id}/result
  - POST /rewrites/{id}/cancel

Zero third-party dependencies (Python 3.9+ stdlib only).
API key is loaded from:
  1. QINGMO_API_KEY env var
  2. ~/.qingmo/api_key.dpapi (Windows DPAPI current-user encrypted)
  3. ~/.qingmo/api_key       (plain local file fallback)

Never prints or logs Authorization headers, API keys, or quote_token values.
Never follows HTTP redirects with Bearer credentials.

Exit codes:
  0  : Success (completed / needs_review / read-only command ok)
  1  : General / usage / network / protocol error
  20 : SKILL_FAILED - Insufficient quota or key budget exceeded
  21 : SKILL_FAILED - API key missing, invalid, expired, or revoked
  22 : SKILL_FAILED - Permission / account / engine denied
  23 : SKILL_FAILED - Account active task limit reached (max 3)
  24 : SKILL_FAILED - Input length exceeded (never truncates silently)
  25 : SKILL_FAILED - Quote changed (price/revision changed; needs user re-confirmation)
  26 : SKILL_FAILED - Rewrite job failed or cancelled server-side
  27 : SKILL_FAILED - Unknown status or non-JSON / redirect anomaly
"""

from __future__ import annotations

import argparse
import base64
import ctypes
import ctypes.wintypes as wintypes
import datetime as dt
import email.utils
import hashlib
import json
import os
import random
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCHEME = "https"
HOST = "qingmo" + "." + "wang"
API_PREFIX = "/api/v1"
BASE_URL = f"{SCHEME}://{HOST}{API_PREFIX}"

HOME_DIR = Path.home()
STATE_DIR = HOME_DIR / ".qingmo"
DPAPI_KEY_FILE = STATE_DIR / "api_key.dpapi"
PLAIN_KEY_FILE = STATE_DIR / "api_key"
JOBS_DIR = STATE_DIR / "jobs"

DEFAULT_TIMEOUT_SEC = 30
MAX_RAW_CODEPOINTS = 30000
MAX_TITLE_CODEPOINTS = 120
MAX_BODY_BYTES = 262144
MAX_TRANSIENT_RETRIES = 3

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_QUOTA = 20
EXIT_AUTH = 21
EXIT_PERMISSION = 22
EXIT_TASK_LIMIT = 23
EXIT_LENGTH = 24
EXIT_QUOTE_CHANGED = 25
EXIT_JOB_FAILED = 26
EXIT_PROTOCOL = 27

TERMINAL_STATUSES = {"completed", "needs_review", "failed", "cancelled"}
ACTIVE_STATUSES = {"queued", "running", "cancelling"}
KNOWN_STATUSES = TERMINAL_STATUSES | ACTIVE_STATUSES


# ---------------------------------------------------------------------------
# Windows DPAPI secret storage (current-user scope)
# ---------------------------------------------------------------------------

class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_byte)),
    ]


def _dpapi_protect(plaintext: bytes) -> bytes:
    if os.name != "nt":
        raise RuntimeError("DPAPI is only available on Windows.")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    buf = ctypes.create_string_buffer(plaintext)
    in_blob = _DATA_BLOB(len(plaintext), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))
    out_blob = _DATA_BLOB()
    # CRYPTPROTECT_UI_FORBIDDEN = 0x1
    ok = crypt32.CryptProtectData(
        ctypes.byref(in_blob), "qingmo-writer-api-key", None, None, None, 0x1, ctypes.byref(out_blob)
    )
    if not ok:
        raise OSError(f"CryptProtectData failed (err={ctypes.GetLastError()})")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _dpapi_unprotect(ciphertext: bytes) -> bytes:
    if os.name != "nt":
        raise RuntimeError("DPAPI is only available on Windows.")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    buf = ctypes.create_string_buffer(ciphertext)
    in_blob = _DATA_BLOB(len(ciphertext), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))
    out_blob = _DATA_BLOB()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob), None, None, None, None, 0x1, ctypes.byref(out_blob)
    )
    if not ok:
        raise OSError(f"CryptUnprotectData failed (err={ctypes.GetLastError()})")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def save_api_key(key: str) -> Path:
    cleaned = key.strip()
    if not cleaned:
        raise ValueError("API key cannot be empty.")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        protected = _dpapi_protect(cleaned.encode("utf-8"))
        DPAPI_KEY_FILE.write_text(base64.b64encode(protected).decode("ascii") + "\n", encoding="ascii")
        return DPAPI_KEY_FILE
    PLAIN_KEY_FILE.write_text(cleaned + "\n", encoding="utf-8")
    try:
        os.chmod(PLAIN_KEY_FILE, 0o600)
    except OSError:
        pass
    return PLAIN_KEY_FILE


def load_api_key() -> Tuple[Optional[str], str]:
    env_key = os.environ.get("QINGMO_API_KEY", "").strip()
    if env_key:
        return env_key, "env:QINGMO_API_KEY"
    if os.name == "nt" and DPAPI_KEY_FILE.is_file():
        raw = base64.b64decode(DPAPI_KEY_FILE.read_text(encoding="ascii").strip())
        return _dpapi_unprotect(raw).decode("utf-8").strip(), str(DPAPI_KEY_FILE)
    if PLAIN_KEY_FILE.is_file():
        return PLAIN_KEY_FILE.read_text(encoding="utf-8").strip(), str(PLAIN_KEY_FILE)
    return None, "missing"


# ---------------------------------------------------------------------------
# HTTP Client (HTTPS-only, strict no-redirect, strict JSON)
# ---------------------------------------------------------------------------

class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirectHandler)


class QingmoError(Exception):
    def __init__(
        self,
        message: str,
        *,
        exit_code: int = EXIT_ERROR,
        http_status: Optional[int] = None,
        error_code: Optional[str] = None,
        request_id: Optional[str] = None,
        retryable: bool = False,
        details: Optional[Dict[str, Any]] = None,
    ):
        super().__init__(message)
        self.message = message
        self.exit_code = exit_code
        self.http_status = http_status
        self.error_code = error_code
        self.request_id = request_id
        self.retryable = retryable
        self.details = details or {}

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": False,
            "skill_failed": True,
            "exit_code": self.exit_code,
            "http_status": self.http_status,
            "error_code": self.error_code,
            "request_id": self.request_id,
            "retryable": self.retryable,
            "message": self.message,
            "details": self.details,
        }


def _parse_retry_after(value: Optional[str]) -> Optional[float]:
    if not value:
        return None
    val = value.strip()
    try:
        secs = float(val)
        return max(0.0, secs)
    except ValueError:
        pass
    try:
        parsed = email.utils.parsedate_to_datetime(val)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        delta = (parsed - dt.datetime.now(dt.timezone.utc)).total_seconds()
        return max(0.0, delta)
    except Exception:
        return None


def _classify_http_error(
    status: int,
    error_code: Optional[str],
    message: str,
    request_id: Optional[str],
    retryable: bool,
) -> QingmoError:
    code = (error_code or "").upper()
    if status == 401 or code in {"API_KEY_INVALID", "API_KEY_EXPIRED", "API_KEY_REVOKED"}:
        return QingmoError(
            f"API Key 校验失败（{code or status}）：{message}。请到青墨网站重新创建或检查 Key，并用 set-key 更新。",
            exit_code=EXIT_AUTH,
            http_status=status,
            error_code=code or "AUTH_ERROR",
            request_id=request_id,
            retryable=False,
        )
    if code in {"INSUFFICIENT_QUOTA", "KEY_BUDGET_EXCEEDED"}:
        return QingmoError(
            f"作家 Skill 使用失败（额度不足 / {code}）：{message}",
            exit_code=EXIT_QUOTA,
            http_status=status,
            error_code=code,
            request_id=request_id,
            retryable=False,
        )
    if status == 403 or code in {"ACCOUNT_DISABLED", "SCOPE_DENIED", "ENGINE_DENIED", "QUOTE_INVALID"}:
        return QingmoError(
            f"权限或令牌受限（{code or status}）：{message}",
            exit_code=EXIT_PERMISSION,
            http_status=status,
            error_code=code or "FORBIDDEN",
            request_id=request_id,
            retryable=False,
        )
    if code == "ACCOUNT_TASK_LIMIT":
        return QingmoError(
            f"账号活动任务已达上限（最多 3 个）：{message}",
            exit_code=EXIT_TASK_LIMIT,
            http_status=status,
            error_code=code,
            request_id=request_id,
            retryable=True,
        )
    if code in {"LENGTH_EXCEEDED", "BODY_TOO_LARGE"} or status == 413:
        return QingmoError(
            f"输入长度或请求体超限（{code or status}）：{message}（绝不静默截断，请分段处理或使用 --chunk）。",
            exit_code=EXIT_LENGTH,
            http_status=status,
            error_code=code or "LENGTH_EXCEEDED",
            request_id=request_id,
            retryable=False,
        )
    if code in {"QUOTE_CHANGED", "QUOTE_EXPIRED"}:
        return QingmoError(
            f"报价状态变化（{code}）：{message}",
            exit_code=EXIT_QUOTE_CHANGED,
            http_status=status,
            error_code=code,
            request_id=request_id,
            retryable=False,
        )
    return QingmoError(
        f"青墨接口返回错误（HTTP {status}, {code or 'UNKNOWN'}）：{message}",
        exit_code=EXIT_ERROR,
        http_status=status,
        error_code=code or f"HTTP_{status}",
        request_id=request_id,
        retryable=retryable,
    )


def _api_request_once(
    method: str,
    path: str,
    api_key: str,
    *,
    payload: Optional[Dict[str, Any]] = None,
    extra_headers: Optional[Dict[str, str]] = None,
    timeout: int = DEFAULT_TIMEOUT_SEC,
) -> Tuple[int, Dict[str, Any], Optional[str], Optional[float]]:
    if not path.startswith("/"):
        path = "/" + path
    url = BASE_URL + path
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or parsed.hostname != HOST:
        raise QingmoError(
            f"安全拦截：拒绝向非青墨 HTTPS 域名发送请求（{parsed.scheme}://{parsed.hostname}）。",
            exit_code=EXIT_PROTOCOL,
            error_code="INVALID_TARGET_HOST",
        )

    headers: Dict[str, str] = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "User-Agent": "qingmo-writer-skill/1.0",
    }
    data_bytes: Optional[bytes] = None
    if payload is not None:
        data_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(data_bytes) > MAX_BODY_BYTES:
            raise QingmoError(
                f"UTF-8 JSON 请求体大小 {len(data_bytes)} 字节超过上限 {MAX_BODY_BYTES} 字节。",
                exit_code=EXIT_LENGTH,
                error_code="BODY_TOO_LARGE",
            )
        headers["Content-Type"] = "application/json"
    if extra_headers:
        headers.update(extra_headers)

    req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)

    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            status = resp.status
            req_id = resp.headers.get("X-Request-ID")
            raw_body = resp.read().decode("utf-8", errors="replace")
            if 300 <= status < 400:
                raise QingmoError(
                    f"检测到异常重定向（HTTP {status}），已拒绝转发凭据，请检查服务入口。",
                    exit_code=EXIT_PROTOCOL,
                    http_status=status,
                    error_code="UNEXPECTED_REDIRECT",
                    request_id=req_id,
                )
            try:
                body_json = json.loads(raw_body)
            except json.JSONDecodeError:
                raise QingmoError(
                    "接口返回非 JSON 响应（可能是网关/验证页），已中止且不会当作正文。",
                    exit_code=EXIT_PROTOCOL,
                    http_status=status,
                    error_code="NON_JSON_RESPONSE",
                    request_id=req_id,
                )
            if not isinstance(body_json, dict):
                raise QingmoError(
                    "接口返回了非对象 JSON，无法解析。",
                    exit_code=EXIT_PROTOCOL,
                    http_status=status,
                    error_code="INVALID_JSON_SHAPE",
                    request_id=req_id,
                )
            return status, body_json, req_id, None
    except urllib.error.HTTPError as e:
        status = e.code
        req_id = e.headers.get("X-Request-ID") if e.headers else None
        retry_after = _parse_retry_after(e.headers.get("Retry-After")) if e.headers else None
        raw_body = e.read().decode("utf-8", errors="replace")
        if 300 <= status < 400:
            raise QingmoError(
                f"检测到异常重定向（HTTP {status}），已拒绝转发凭据，请检查服务入口。",
                exit_code=EXIT_PROTOCOL,
                http_status=status,
                error_code="UNEXPECTED_REDIRECT",
                request_id=req_id,
            )
        try:
            err_json = json.loads(raw_body)
        except json.JSONDecodeError:
            err_json = None
        if isinstance(err_json, dict) and isinstance(err_json.get("error"), dict):
            err_obj = err_json["error"]
            err_code = err_obj.get("code")
            err_msg = err_obj.get("message") or raw_body[:300]
            retryable = bool(err_obj.get("retryable", False))
            req_id = err_json.get("request_id") or req_id
            exc = _classify_http_error(status, err_code, err_msg, req_id, retryable)
            if retry_after is not None:
                exc.details["retry_after_sec"] = retry_after
            raise exc
        raise QingmoError(
            f"接口返回非标准错误（HTTP {status}，非 JSON 响应），请检查网络或服务入口。",
            exit_code=EXIT_PROTOCOL if status not in {429, 500, 502, 503, 504} else EXIT_ERROR,
            http_status=status,
            error_code=f"HTTP_{status}_NON_JSON",
            request_id=req_id,
            retryable=(status in {429, 500, 502, 503, 504}),
            details={"retry_after_sec": retry_after} if retry_after is not None else {},
        )
    except urllib.error.URLError as e:
        raise QingmoError(
            f"网络请求失败：{e.reason}",
            exit_code=EXIT_ERROR,
            error_code="NETWORK_ERROR",
            retryable=True,
        )
    except TimeoutError:
        raise QingmoError(
            f"单次 HTTP 请求超时（>{timeout}s）。",
            exit_code=EXIT_ERROR,
            error_code="HTTP_TIMEOUT",
            retryable=True,
        )


def api_request(
    method: str,
    path: str,
    api_key: str,
    *,
    payload: Optional[Dict[str, Any]] = None,
    extra_headers: Optional[Dict[str, str]] = None,
    allow_transient_retry: bool = True,
) -> Tuple[int, Dict[str, Any], Optional[str]]:
    backoff_schedule = [2.0, 4.0, 8.0]
    attempt = 0
    while True:
        try:
            status, body, req_id, _ = _api_request_once(
                method, path, api_key, payload=payload, extra_headers=extra_headers
            )
            return status, body, req_id
        except QingmoError as e:
            transient = (
                e.http_status in {429, 500, 502, 503, 504}
                or e.error_code in {"NETWORK_ERROR", "HTTP_TIMEOUT"}
            )
            if not allow_transient_retry or not transient or attempt >= MAX_TRANSIENT_RETRIES:
                raise
            wait_sec = e.details.get("retry_after_sec")
            if wait_sec is None:
                wait_sec = backoff_schedule[min(attempt, len(backoff_schedule) - 1)] + random.uniform(0.1, 0.8)
            wait_sec = min(float(wait_sec), 60.0)
            print(
                f"[qingmo-writer] 临时异常（{e.error_code}），{wait_sec:.1f}s 后保持原请求重试（{attempt + 1}/{MAX_TRANSIENT_RETRIES}）...",
                file=sys.stderr,
            )
            time.sleep(wait_sec)
            attempt += 1


# ---------------------------------------------------------------------------
# Helpers: Beijing time, char counting, job persistence, chunking
# ---------------------------------------------------------------------------

def format_bj_time(utc_str: Optional[str]) -> str:
    if not utc_str:
        return "未知"
    try:
        parsed = dt.datetime.fromisoformat(utc_str.replace("Z", "+00:00"))
        bj = parsed.astimezone(dt.timezone(dt.timedelta(hours=8)))
        return bj.strftime("%Y-%m-%d %H:%M:%S (UTC+8)")
    except Exception:
        return utc_str


def count_billable_chars_approx(text: str) -> int:
    # Approximate Qingmo billable rule: non-whitespace Unicode code points (punctuation counted, whitespace excluded).
    # Final charge always uses server quote.
    return sum(1 for ch in text if not ch.isspace())


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def save_job_record(record: Dict[str, Any]) -> Path:
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    req_uuid = record["idempotency_key"]
    p = JOBS_DIR / f"{req_uuid}.json"
    safe_record = {k: v for k, v in record.items() if k not in {"quote_token", "api_key"}}
    p.write_text(json.dumps(safe_record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return p


def split_into_chunks(text: str, max_billable: int, max_raw: int = MAX_RAW_CODEPOINTS) -> List[str]:
    """Losslessly split text on paragraph boundaries (blank lines, then single newlines) without trimming."""
    if count_billable_chars_approx(text) <= max_billable and len(text) <= max_raw:
        return [text]

    # Use a slight safety margin (92%) because server whitespace rules could count a rare char slightly differently
    target_billable = max(500, int(max_billable * 0.92))
    target_raw = max(1000, int(max_raw * 0.92))

    # Keep line endings verbatim so joining chunks reproduces the exact original text
    lines = text.splitlines(keepends=True)
    chunks: List[str] = []
    cur: List[str] = []
    cur_bill = 0
    cur_raw = 0

    for line in lines:
        lb = count_billable_chars_approx(line)
        lr = len(line)
        if lb > target_billable or lr > target_raw:
            # Flush current chunk first
            if cur:
                chunks.append("".join(cur))
                cur, cur_bill, cur_raw = [], 0, 0
            # Split single huge line on sentence punctuation without losing characters
            buf: List[str] = []
            bb, br = 0, 0
            for ch in line:
                cb = 0 if ch.isspace() else 1
                if (bb + cb > target_billable or br + 1 > target_raw) and buf:
                    chunks.append("".join(buf))
                    buf, bb, br = [], 0, 0
                buf.append(ch)
                bb += cb
                br += 1
            if buf:
                chunks.append("".join(buf))
            continue

        if cur and (cur_bill + lb > target_billable or cur_raw + lr > target_raw):
            chunks.append("".join(cur))
            cur, cur_bill, cur_raw = [], 0, 0
        cur.append(line)
        cur_bill += lb
        cur_raw += lr

    if cur:
        chunks.append("".join(cur))

    assert "".join(chunks) == text, "Chunking invariant violated!"
    return chunks


# ---------------------------------------------------------------------------
# Quota & Engine Gate
# ---------------------------------------------------------------------------

def fetch_usage_and_engines(api_key: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    _, usage, _ = api_request("GET", "/usage", api_key)
    _, engines, _ = api_request("GET", "/engines", api_key)
    return usage, engines


def select_engine(engines_resp: Dict[str, Any], requested_id: Optional[str]) -> Dict[str, Any]:
    items = engines_resp.get("items") or []
    enabled = [e for e in items if e.get("enabled")]
    if not enabled:
        raise QingmoError(
            "当前密钥下没有可用的启用引擎。",
            exit_code=EXIT_PERMISSION,
            error_code="ENGINE_UNAVAILABLE",
        )
    if requested_id:
        for e in enabled:
            if e.get("id") == requested_id:
                return e
        raise QingmoError(
            f"请求的引擎 `{requested_id}` 不可用或未授权。可用引擎：{[e.get('id') for e in enabled]}",
            exit_code=EXIT_PERMISSION,
            error_code="ENGINE_UNAVAILABLE",
        )
    return enabled[0]


def check_quota_sufficient(
    usage: Dict[str, Any],
    required_points: int,
    quote_resp: Optional[Dict[str, Any]] = None,
) -> None:
    account = usage.get("account") or {}
    limits = usage.get("limits") or {}

    avail = quote_resp.get("account_available_points") if quote_resp and "account_available_points" in quote_resp else account.get("available_points", 0)
    daily_rem = quote_resp.get("key_remaining_daily_points") if quote_resp and "key_remaining_daily_points" in quote_resp else limits.get("daily_remaining_points", 0)
    total_rem = limits.get("total_remaining_points")

    reasons = []
    if avail is None or avail <= 0 or avail < required_points:
        reasons.append(f"账户可用余额不足（可用 {avail} 点，需要 {required_points} 点）")
    if daily_rem is not None and (daily_rem <= 0 or daily_rem < required_points):
        reasons.append(f"本 Key 今日剩余额度不足（今日剩余 {daily_rem} 点，需要 {required_points} 点）")
    if total_rem is not None and (total_rem <= 0 or total_rem < required_points):
        reasons.append(f"本 Key 总预算剩余额度不足（总剩余 {total_rem} 点，需要 {required_points} 点）")

    if reasons:
        raise QingmoError(
            "作家 Skill 使用失败（额度不足）：" + "；".join(reasons) + "。请到青墨网站补充额度或调整 Key 预算。",
            exit_code=EXIT_QUOTA,
            error_code="INSUFFICIENT_QUOTA",
            details={
                "required_points": required_points,
                "account_available_points": avail,
                "key_daily_remaining_points": daily_rem,
                "key_total_remaining_points": total_rem,
            },
        )


def validate_text_and_title(text: str, title: str, max_input_chars: int) -> None:
    if not isinstance(text, str) or len(text) == 0:
        raise QingmoError("待改写文本不能为空。", exit_code=EXIT_ERROR, error_code="INVALID_INPUT")
    if len(title) > MAX_TITLE_CODEPOINTS:
        raise QingmoError(
            f"标题长度 {len(title)} 超过上限 {MAX_TITLE_CODEPOINTS} 个字符。",
            exit_code=EXIT_LENGTH,
            error_code="INVALID_INPUT",
        )
    billable = count_billable_chars_approx(text)
    if billable <= 0:
        raise QingmoError("待改写文本不含有效非空白字符。", exit_code=EXIT_ERROR, error_code="INVALID_INPUT")
    if len(text) > MAX_RAW_CODEPOINTS or billable > max_input_chars:
        raise QingmoError(
            f"文本超长（原始 {len(text)} 字符 / 约 {billable} 计费字符；上限 原始 {MAX_RAW_CODEPOINTS} / 计费 {max_input_chars}）。"
            "协议禁止静默截断，请分段调用或传入 --chunk 进行无损分段改写。",
            exit_code=EXIT_LENGTH,
            error_code="LENGTH_EXCEEDED",
            details={
                "raw_codepoints": len(text),
                "approx_billable_chars": billable,
                "max_raw_codepoints": MAX_RAW_CODEPOINTS,
                "max_input_chars": max_input_chars,
            },
        )


# ---------------------------------------------------------------------------
# Core Single-Chunk Rewrite Flow
# ---------------------------------------------------------------------------

def run_single_rewrite(
    api_key: str,
    text: str,
    title: str,
    engine_id: str,
    usage: Dict[str, Any],
    *,
    dry_run: bool = False,
    poll_timeout_sec: int = 900,
    input_path: Optional[str] = None,
) -> Dict[str, Any]:
    # 1. Request quote (read-only, no charge)
    quote_payload = {
        "text": text,
        "title": title,
        "engine_id": engine_id,
    }
    _, quote, quote_req_id = api_request("POST", "/rewrite-quotes", api_key, payload=quote_payload)
    reserved_points = int(quote.get("reserved_points", 0))
    quote_token = quote.get("quote_token", "")
    quoted_revision = (quote.get("engine") or {}).get("revision")

    # 2. Strict quota gate
    check_quota_sufficient(usage, reserved_points, quote_resp=quote)

    summary_quote = {
        "input_chars": quote.get("input_chars"),
        "reserved_points": reserved_points,
        "unit": quote.get("unit", "points"),
        "engine": quote.get("engine"),
        "expires_in_seconds": quote.get("expires_in_seconds"),
        "account_available_points": quote.get("account_available_points"),
        "key_remaining_daily_points": quote.get("key_remaining_daily_points"),
        "request_id": quote_req_id,
    }

    if dry_run:
        return {
            "ok": True,
            "mode": "quote",
            "quote": summary_quote,
        }

    # 3. Generate & persist Idempotency-Key UUID v4 BEFORE submit
    req_uuid = str(uuid.uuid4())
    record: Dict[str, Any] = {
        "idempotency_key": req_uuid,
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "input_path": input_path,
        "text_sha256": sha256_text(text),
        "title": title,
        "engine_id": engine_id,
        "quoted_revision": quoted_revision,
        "quoted_points": reserved_points,
        "job_id": None,
        "status": "pending_submit",
    }
    record_path = save_job_record(record)

    # 4. Submit rewrite task (idempotent; retry uses SAME UUID)
    create_payload = {
        "text": text,
        "title": title,
        "engine_id": engine_id,
        "quote_token": quote_token,
    }
    try:
        _, created, create_req_id = api_request(
            "POST",
            "/rewrites",
            api_key,
            payload=create_payload,
            extra_headers={"Idempotency-Key": req_uuid},
            allow_transient_retry=True,
        )
    except QingmoError as e:
        # Handle QUOTE_EXPIRED / QUOTE_CHANGED per spec section 5
        if e.error_code in {"QUOTE_EXPIRED", "QUOTE_CHANGED"}:
            _, new_quote, _ = api_request("POST", "/rewrite-quotes", api_key, payload=quote_payload)
            new_points = int(new_quote.get("reserved_points", 0))
            new_rev = (new_quote.get("engine") or {}).get("revision")
            check_quota_sufficient(usage, new_points, quote_resp=new_quote)
            if new_points != reserved_points or new_rev != quoted_revision:
                record["status"] = "quote_changed_halted"
                save_job_record(record)
                raise QingmoError(
                    f"重新报价后价格或引擎修订发生变化（原 {reserved_points} 点/{quoted_revision} → 新 {new_points} 点/{new_rev}），已暂停提交，需用户重新确认。",
                    exit_code=EXIT_QUOTE_CHANGED,
                    error_code="QUOTE_CHANGED",
                    details={"old_points": reserved_points, "new_points": new_points, "old_revision": quoted_revision, "new_revision": new_rev},
                )
            create_payload["quote_token"] = new_quote.get("quote_token", "")
            _, created, create_req_id = api_request(
                "POST",
                "/rewrites",
                api_key,
                payload=create_payload,
                extra_headers={"Idempotency-Key": req_uuid},
                allow_transient_retry=True,
            )
        else:
            record["status"] = f"submit_error:{e.error_code}"
            save_job_record(record)
            raise

    job_id = created.get("id")
    if not job_id:
        raise QingmoError("创建任务响应缺少任务 id。", exit_code=EXIT_PROTOCOL, error_code="MISSING_JOB_ID", request_id=create_req_id)

    record["job_id"] = job_id
    record["status"] = created.get("status", "queued")
    record["create_request_id"] = create_req_id
    save_job_record(record)

    # 5. Poll until terminal state
    status_obj = poll_job_until_terminal(
        api_key,
        job_id,
        initial_status=created.get("status"),
        initial_poll_ms=int(created.get("poll_after_ms", 3000) or 3000),
        timeout_sec=poll_timeout_sec,
        record=record,
    )

    final_status = status_obj.get("status")
    if final_status in {"failed", "cancelled"}:
        task_err = status_obj.get("error") or {}
        billing = status_obj.get("billing") or {}
        raise QingmoError(
            f"改写任务终态为 {final_status}（job_id={job_id}）：{task_err.get('message') or '无新正文'}",
            exit_code=EXIT_JOB_FAILED,
            error_code=task_err.get("code") or f"JOB_{final_status.upper()}",
            details={"job_id": job_id, "status": final_status, "billing": billing, "task_error": task_err, "record_path": str(record_path)},
        )

    # 6. Fetch result (only for completed / needs_review)
    _, result_obj, result_req_id = api_request("GET", f"/rewrites/{job_id}/result", api_key)
    record["status"] = result_obj.get("status", final_status)
    record["billing"] = result_obj.get("billing")
    record["warnings"] = result_obj.get("warnings") or []
    record["result_expires_at"] = result_obj.get("result_expires_at")
    record["result_request_id"] = result_req_id
    save_job_record(record)

    # Persist local copy of result text immediately (server retention is 7 days)
    result_text = result_obj.get("text", "")
    local_result_file = JOBS_DIR / f"{req_uuid}.result.txt"
    local_result_file.write_text(result_text, encoding="utf-8")

    return {
        "ok": True,
        "mode": "rewrite",
        "job_id": job_id,
        "idempotency_key": req_uuid,
        "status": result_obj.get("status", final_status),
        "text": result_text,
        "warnings": result_obj.get("warnings") or [],
        "billing": result_obj.get("billing") or {},
        "engine": result_obj.get("engine") or quote.get("engine"),
        "result_expires_at": result_obj.get("result_expires_at"),
        "result_expires_at_bj": format_bj_time(result_obj.get("result_expires_at")),
        "local_result_file": str(local_result_file),
        "record_path": str(record_path),
    }


def poll_job_until_terminal(
    api_key: str,
    job_id: str,
    *,
    initial_status: Optional[str] = None,
    initial_poll_ms: int = 3000,
    timeout_sec: int = 900,
    record: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    deadline = time.monotonic() + timeout_sec
    poll_ms = max(1000, initial_poll_ms)

    if initial_status in TERMINAL_STATUSES:
        _, obj, _ = api_request("GET", f"/rewrites/{job_id}", api_key)
        return obj

    while True:
        if time.monotonic() > deadline:
            raise QingmoError(
                f"等待任务 {job_id} 超时（>{timeout_sec}s）。任务仍在服务端运行，可用 `poll --job-id {job_id}` 继续查询。",
                exit_code=EXIT_ERROR,
                error_code="POLL_TIMEOUT",
                details={"job_id": job_id},
            )
        time.sleep(min(poll_ms / 1000.0, 15.0))
        _, status_obj, req_id = api_request("GET", f"/rewrites/{job_id}", api_key)
        st = status_obj.get("status")
        if record is not None:
            record["status"] = st
            record["last_polled_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
            save_job_record(record)

        if st not in KNOWN_STATUSES:
            raise QingmoError(
                f"遇到未知任务状态 `{st}`（job_id={job_id}），已保存任务记录并停止自动提交，请检查协议更新。",
                exit_code=EXIT_PROTOCOL,
                error_code="UNKNOWN_TASK_STATUS",
                request_id=req_id,
                details={"job_id": job_id, "status": st},
            )

        prog = status_obj.get("progress") or {}
        cur = prog.get("current", 0)
        tot = prog.get("total", 0)
        prog_str = f"{cur}/{tot}" if tot and tot > 0 else f"{cur}/?"
        print(f"[qingmo-writer] job={job_id} status={st} progress={prog_str}", file=sys.stderr)

        if st in TERMINAL_STATUSES:
            return status_obj

        next_ms = status_obj.get("poll_after_ms")
        poll_ms = max(2000, int(next_ms)) if isinstance(next_ms, (int, float)) and next_ms > 0 else 5000


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------

def cmd_set_key(args: argparse.Namespace) -> int:
    if args.file:
        key = Path(args.file).read_text(encoding="utf-8").strip()
    elif args.stdin:
        key = sys.stdin.read().strip()
    else:
        raise QingmoError("请通过 --file <路径> 或 --stdin 提供 Key（避免在命令行历史暴露明文）。", exit_code=EXIT_ERROR)
    saved_path = save_api_key(key)
    # Verify round-trip read without printing the key
    loaded, src = load_api_key()
    if loaded != key:
        raise QingmoError("密钥加密校验失败。", exit_code=EXIT_ERROR)
    out = {"ok": True, "stored_at": str(saved_path), "storage_mode": "windows_dpapi" if os.name == "nt" else "file_0600", "verified_source": src}
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return EXIT_OK


def _require_key() -> str:
    key, _ = load_api_key()
    if not key:
        raise QingmoError(
            "未配置青墨 API Key。请设置环境变量 QINGMO_API_KEY 或运行 `python qingmo_rewrite.py set-key --file <key路径>`。",
            exit_code=EXIT_AUTH,
            error_code="API_KEY_MISSING",
        )
    return key


def cmd_status(args: argparse.Namespace) -> int:
    api_key = _require_key()
    usage, engines = fetch_usage_and_engines(api_key)
    key_info = usage.get("key") or {}
    acct = usage.get("account") or {}
    limits = usage.get("limits") or {}

    avail = acct.get("available_points", 0)
    daily_rem = limits.get("daily_remaining_points", 0)
    total_rem = limits.get("total_remaining_points")
    quota_ok = (avail > 0) and (daily_rem is None or daily_rem > 0) and (total_rem is None or total_rem > 0)

    out = {
        "ok": True,
        "quota_available": quota_ok,
        "key": {
            "id": key_info.get("id"),
            "name": key_info.get("name"),
            "expires_at": key_info.get("expires_at"),
            "expires_at_bj": format_bj_time(key_info.get("expires_at")),
        },
        "account": acct,
        "limits": limits,
        "engines": engines.get("items") or [],
        "unit": usage.get("unit", "points"),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return EXIT_OK if quota_ok else EXIT_QUOTA


def _read_input_text(args: argparse.Namespace) -> Tuple[str, Optional[str]]:
    if args.file:
        p = Path(args.file)
        if not p.is_file():
            raise QingmoError(f"输入文件不存在：{p}", exit_code=EXIT_ERROR, error_code="FILE_NOT_FOUND")
        return p.read_text(encoding="utf-8"), str(p.resolve())
    if args.stdin:
        return sys.stdin.read(), None
    if args.text is not None:
        return args.text, None
    raise QingmoError("请通过 --file、--stdin 或 --text 提供待改写文本。", exit_code=EXIT_ERROR, error_code="MISSING_INPUT")


def cmd_quote_or_rewrite(args: argparse.Namespace, *, dry_run: bool) -> int:
    api_key = _require_key()
    text, input_path = _read_input_text(args)
    title = args.title or ""

    usage, engines = fetch_usage_and_engines(api_key)
    engine = select_engine(engines, args.engine)
    engine_id = engine["id"]
    max_input_chars = int(engine.get("max_input_chars") or (usage.get("limits") or {}).get("max_input_chars") or 10000)

    # Pre-check zero balance before even quoting
    check_quota_sufficient(usage, 1)

    chunks: List[str]
    if getattr(args, "chunk", False):
        chunks = split_into_chunks(text, max_input_chars)
    else:
        validate_text_and_title(text, title, max_input_chars)
        chunks = [text]

    if len(chunks) == 1:
        res = run_single_rewrite(
            api_key,
            chunks[0],
            title,
            engine_id,
            usage,
            dry_run=dry_run,
            poll_timeout_sec=getattr(args, "timeout", 900),
            input_path=input_path,
        )
        if not dry_run and args.output:
            Path(args.output).write_text(res["text"], encoding="utf-8")
            res["written_to"] = str(Path(args.output).resolve())
        if getattr(args, "json", False) or dry_run or not args.output:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            meta = {k: v for k, v in res.items() if k != "text"}
            print(json.dumps(meta, ensure_ascii=False, indent=2))
        return EXIT_OK

    # Multi-chunk lossless mode: quote ALL chunks upfront and verify TOTAL cost against quota first
    chunk_quotes = []
    total_points = 0
    for idx, ch_text in enumerate(chunks, 1):
        ch_title = f"{title} ({idx}/{len(chunks)})" if title else ""
        if len(ch_title) > MAX_TITLE_CODEPOINTS:
            ch_title = title[: MAX_TITLE_CODEPOINTS - 10] + f" ({idx}/{len(chunks)})"
        _, q, q_req = api_request(
            "POST",
            "/rewrite-quotes",
            api_key,
            payload={"text": ch_text, "title": ch_title, "engine_id": engine_id},
        )
        pts = int(q.get("reserved_points", 0))
        total_points += pts
        chunk_quotes.append({"chunk_index": idx, "title": ch_title, "input_chars": q.get("input_chars"), "reserved_points": pts, "request_id": q_req})

    check_quota_sufficient(usage, total_points)

    if dry_run:
        out = {
            "ok": True,
            "mode": "quote_chunked",
            "chunk_count": len(chunks),
            "total_reserved_points": total_points,
            "engine_id": engine_id,
            "chunks": chunk_quotes,
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return EXIT_OK

    rewritten_parts: List[str] = []
    all_warnings: List[Dict[str, Any]] = []
    job_summaries: List[Dict[str, Any]] = []
    total_charged = 0
    total_refunded = 0

    for idx, ch_text in enumerate(chunks, 1):
        ch_title = chunk_quotes[idx - 1]["title"]
        print(f"[qingmo-writer] 正在处理分段 {idx}/{len(chunks)}...", file=sys.stderr)
        # Re-read live usage before each chunk (multi-client safe per spec section 7)
        live_usage, _ = fetch_usage_and_engines(api_key)
        r = run_single_rewrite(
            api_key,
            ch_text,
            ch_title,
            engine_id,
            live_usage,
            dry_run=False,
            poll_timeout_sec=getattr(args, "timeout", 900),
            input_path=input_path,
        )
        rewritten_parts.append(r["text"])
        for w in r.get("warnings") or []:
            w_copy = dict(w)
            w_copy["chunk_index"] = idx
            all_warnings.append(w_copy)
        b = r.get("billing") or {}
        total_charged += int(b.get("charged_points", 0) or 0)
        total_refunded += int(b.get("refunded_points", 0) or 0)
        job_summaries.append({
            "chunk_index": idx,
            "job_id": r["job_id"],
            "status": r["status"],
            "billing": b,
            "local_result_file": r["local_result_file"],
        })

    merged = "".join(rewritten_parts)
    if args.output:
        Path(args.output).write_text(merged, encoding="utf-8")

    out = {
        "ok": True,
        "mode": "rewrite_chunked",
        "chunk_count": len(chunks),
        "status": "needs_review" if all_warnings or any(j["status"] == "needs_review" for j in job_summaries) else "completed",
        "total_charged_points": total_charged,
        "total_refunded_points": total_refunded,
        "warnings": all_warnings,
        "jobs": job_summaries,
        "written_to": str(Path(args.output).resolve()) if args.output else None,
    }
    if not args.output or getattr(args, "json", False):
        out["text"] = merged
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return EXIT_OK


def cmd_poll(args: argparse.Namespace) -> int:
    api_key = _require_key()
    if args.wait:
        obj = poll_job_until_terminal(api_key, args.job_id, timeout_sec=args.timeout)
    else:
        _, obj, _ = api_request("GET", f"/rewrites/{args.job_id}", api_key)
    print(json.dumps(obj, ensure_ascii=False, indent=2))
    return EXIT_OK


def cmd_result(args: argparse.Namespace) -> int:
    api_key = _require_key()
    _, obj, _ = api_request("GET", f"/rewrites/{args.job_id}/result", api_key)
    if args.output:
        Path(args.output).write_text(obj.get("text", ""), encoding="utf-8")
        obj["written_to"] = str(Path(args.output).resolve())
    print(json.dumps(obj, ensure_ascii=False, indent=2))
    return EXIT_OK


def cmd_cancel(args: argparse.Namespace) -> int:
    api_key = _require_key()
    _, obj, _ = api_request("POST", f"/rewrites/{args.job_id}/cancel", api_key, payload={})
    print(json.dumps(obj, ensure_ascii=False, indent=2))
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="qingmo_rewrite.py",
        description="青墨作家 Skill（收费文档改写润色 CLI，遵循青墨 API v1 协议）",
    )
    sub = p.add_subparsers(dest="command", required=True)

    sp_key = sub.add_parser("set-key", help="将个人 API Key 安全加密保存到本机 (~/.qingmo/api_key.dpapi)")
    sp_key.add_argument("--file", help="包含 API Key 的本地文件路径")
    sp_key.add_argument("--stdin", action="store_true", help="从标准输入读取 API Key")

    sub.add_parser("status", help="只读检查 Key 有效性、余额、每日限额和可用引擎（不扣点）")

    for name, help_txt in (
        ("quote", "只读获取报价并校验余额/限额是否足够（不扣点；额度不足返回退出码 20）"),
        ("rewrite", "完整异步改写：查额度 → 报价校验 → 幂等提交 → 轮询 → 取结果（额度不足返回退出码 20）"),
    ):
        sp = sub.add_parser(name, help=help_txt)
        sp.add_argument("--file", help="待改写文本文件（UTF-8）")
        sp.add_argument("--stdin", action="store_true", help="从 stdin 读取待改写文本")
        sp.add_argument("--text", help="直接传入短文本")
        sp.add_argument("--title", default="", help="可选标题（最多 120 字符）")
        sp.add_argument("--engine", default=None, help="指定引擎 ID（默认自动选第一个启用引擎，如 rewrite-2.0）")
        sp.add_argument("--chunk", action="store_true", help="超长文档按段落边界无损分段并先整单报价校额")
        sp.add_argument("--output", help="将改写后正文保存到指定文件（绝不静默覆盖原稿）")
        sp.add_argument("--json", action="store_true", help="在 JSON 输出中包含完整正文")
        sp.add_argument("--timeout", type=int, default=900, help="异步轮询最长等待秒数（默认 900）")

    sp_poll = sub.add_parser("poll", help="按任务 ID 查询进度或等待终态")
    sp_poll.add_argument("--job-id", required=True)
    sp_poll.add_argument("--wait", action="store_true", help="持续轮询直至终态")
    sp_poll.add_argument("--timeout", type=int, default=900)

    sp_res = sub.add_parser("result", help="按任务 ID 获取已完成正文")
    sp_res.add_argument("--job-id", required=True)
    sp_res.add_argument("--output", help="保存到指定文件")

    sp_cancel = sub.add_parser("cancel", help="取消排队中或运行中的任务")
    sp_cancel.add_argument("--job-id", required=True)

    return p


def main(argv: Optional[List[str]] = None) -> int:
    # Ensure UTF-8 stdout/stderr on Windows consoles
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "set-key":
            return cmd_set_key(args)
        if args.command == "status":
            return cmd_status(args)
        if args.command == "quote":
            return cmd_quote_or_rewrite(args, dry_run=True)
        if args.command == "rewrite":
            return cmd_quote_or_rewrite(args, dry_run=False)
        if args.command == "poll":
            return cmd_poll(args)
        if args.command == "result":
            return cmd_result(args)
        if args.command == "cancel":
            return cmd_cancel(args)
        parser.print_help()
        return EXIT_ERROR
    except QingmoError as e:
        print(json.dumps(e.to_dict(), ensure_ascii=False, indent=2))
        return e.exit_code
    except KeyboardInterrupt:
        print(json.dumps({"ok": False, "skill_failed": True, "error_code": "INTERRUPTED", "message": "用户中断；服务端已接收任务不会自动取消，请用 poll/cancel 管理。"}, ensure_ascii=False, indent=2))
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())