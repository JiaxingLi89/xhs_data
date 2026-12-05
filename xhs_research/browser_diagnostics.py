"""Allowlisted browser diagnostics: never persist raw URLs or payloads."""
import json
import os
import re
import sys
from datetime import datetime, timezone
from urllib.parse import urlparse

from .errors import BrowserDisconnected

SAFE_PATHS = {
    "/", "/explore", "/api/sns/web/v1/user/selfinfo",
    "/api/sns/web/v1/search/notes", "/api/sns/web/v1/feed",
    "/api/sns/web/v2/comment/page",
}
SAFE_HOSTS = {"xiaohongshu.com", "www.xiaohongshu.com", "edith.xiaohongshu.com"}
SAFE_TYPES = {"document", "stylesheet", "image", "media", "font", "script",
              "texttrack", "xhr", "fetch", "eventsource", "websocket", "manifest", "other"}
SAFE_NET_ERRORS = {
    "ERR_PROXY_CONNECTION_FAILED", "ERR_TUNNEL_CONNECTION_FAILED", "ERR_SOCKS_CONNECTION_FAILED",
    "ERR_NAME_NOT_RESOLVED", "ERR_INTERNET_DISCONNECTED", "ERR_NETWORK_CHANGED",
    "ERR_CONNECTION_REFUSED", "ERR_CONNECTION_CLOSED", "ERR_CONNECTION_RESET",
    "ERR_TIMED_OUT", "ERR_CONNECTION_TIMED_OUT", "ERR_CERT_AUTHORITY_INVALID",
    "ERR_SSL_PROTOCOL_ERROR", "ERR_EMPTY_RESPONSE", "ERR_ABORTED", "ERR_FAILED",
    "ENOTFOUND", "EAI_AGAIN", "ETIMEDOUT", "ECONNREFUSED", "ECONNRESET",
    "ECONNABORTED", "EPIPE", "ENETUNREACH", "EHOSTUNREACH",
}


def _append_diagnostic(directory, row):
    fd = os.open(directory / "browser-diagnostics.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as stream:
        stream.write(json.dumps(row, ensure_ascii=False) + "\n")


def _network_error_code(exc, fallback):
    if isinstance(exc, BrowserDisconnected) or type(exc).__name__ == "TargetClosedError":
        return "browser_disconnected"
    if isinstance(exc, TimeoutError) or type(exc).__name__ == "TimeoutError":
        return "timeout"
    # The rest of a Playwright exception can include URLs, cookies and signed headers.
    first_line = str(exc).partition("\n")[0]
    message = re.sub(r"^(?:Page\.goto|APIRequestContext\.fetch):\s*", "", first_line, flags=re.I)
    match = re.match(r"(?:net::|(?:getaddrinfo|connect|read|write) )?([A-Z][A-Z0-9_]+)(?:\s|$)", message)
    if match and match[1] in SAFE_NET_ERRORS:
        return match[1]
    if re.match(r"(?:Timeout \d+ms exceeded|Request timed out after \d+ms)\b", message):
        return "timeout"
    if message == "socket hang up":
        return "socket_hang_up"
    return fallback


def record_network_failure(directory, kind, exc, now, *, step="连接接口"):
    login = kind == "login_page"
    code = _network_error_code(exc, "browser_error" if login else "transport_error")
    label = "登录诊断" if login else f"接口诊断（{kind}）"
    message = f"{label}：{step}失败（{code}）。"
    if code in {"ERR_PROXY_CONNECTION_FAILED", "ERR_TUNNEL_CONNECTION_FAILED", "ERR_SOCKS_CONNECTION_FAILED"}:
        message += "Chrome 无法连接到代理。" if login else "代理连接失败。"
    elif code in {"ERR_NAME_NOT_RESOLVED", "ENOTFOUND", "EAI_AGAIN"}:
        message += "DNS 域名解析失败。"
    elif code in {"ERR_TIMED_OUT", "ERR_CONNECTION_TIMED_OUT", "ETIMEDOUT", "timeout"}:
        message += "操作超时。"
    print(message, file=sys.stderr)
    try:
        _append_diagnostic(directory, {"time": datetime.fromtimestamp(now, timezone.utc).isoformat(),
                                       "event": "login_page_failed" if login else "api_request_failed",
                                       "request_kind": kind, "step": step, "code": code})
    except OSError:
        print("网络诊断文件写入失败。", file=sys.stderr)


def record_restriction(directory, response, now, phase):
    """Logging failures must never prevent the existing risk pause."""
    try:
        parsed = urlparse(response.url)
        path = parsed.path
        if path not in SAFE_PATHS:
            if path.startswith("/explore/"):
                path = "/explore/<redacted>"
            elif path.startswith("/user/profile/"):
                path = "/user/profile/<redacted>"
            else:
                path = "<redacted>"
        resource_type = response.request.resource_type
        row = {
            "time": datetime.fromtimestamp(now, timezone.utc).isoformat(),
            "event": "browser_page_restricted",
            "status": response.status,
            "host": parsed.hostname if parsed.hostname in SAFE_HOSTS else "<subdomain>.xiaohongshu.com",
            "path": path,
            "resource_type": resource_type if resource_type in SAFE_TYPES else "other",
            "phase": phase if phase in {"startup", "login_page", "auth_check", "collection"} else "unknown",
        }
        _append_diagnostic(directory, row)
        print("浏览器受限诊断：" + json.dumps(row, ensure_ascii=False)
              + "；已保存至 browser-diagnostics.jsonl（采集数据目录）。", file=sys.stderr)
    except Exception:
        # Do not print exception text: it may include a raw URL or credentials.
        print("浏览器受限诊断写入失败；原有暂停规则仍生效。", file=sys.stderr)
