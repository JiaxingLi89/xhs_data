from __future__ import annotations

import importlib.metadata
import json
import math
import os
import sys
from datetime import timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote, urlparse

from .errors import (AuthExpired, BrowserDisconnected, NetworkFailure, ProtocolError,
                     RiskBlocked, SetupError, StaleLink, Unavailable)
from .mediacrawler_protocol import auth_request, comments_request, detail_request, search_request
from .browser_diagnostics import record_network_failure, record_restriction
from .runtime import local_day, restrict_permissions
from .validation import authenticated


PINNED_DEPENDENCIES = {"playwright": "1.61.0", "xhshow": "0.2.0"}
VISIBLE_LOGIN_PROMPT = ".login-container:visible, img.qrcode-img:visible"


def live_dependencies():
    issues = []
    if sys.version_info < (3, 10):
        issues.append("实采需要 Python >= 3.10，建议 Python 3.12。")
    for package, version in PINNED_DEPENDENCIES.items():
        try:
            found = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            found = None
        if found != version:
            issues.append("需要 %s==%s，当前为 %s。" % (package, version, found or "未安装"))
    return issues


def retry_after(value, now):
    try:
        seconds = float(value)
        return max(0, seconds) if math.isfinite(seconds) else 86400
    except (TypeError, ValueError):
        try:
            parsed = parsedate_to_datetime(value)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return max(0, parsed.timestamp() - now)
        except (TypeError, ValueError, OverflowError):
            return 86400


def classify_response(status, headers, body, now, *, request_kind=None):
    try:
        return _classify_response(status, headers, body, now, request_kind)
    except ProtocolError as exc:
        exc.diagnostic.update(stage="response", http_status=status,
                              body_type=type(body).__name__)
        if isinstance(body, dict):
            code = str(body.get("code", ""))
            # Only numeric platform codes; never copy arbitrary messages or values.
            if code.lstrip("-").isdigit() and len(code) <= 16:
                exc.diagnostic["platform_code"] = code
            exc.diagnostic["data_type"] = type(body.get("data")).__name__
            exc.diagnostic["success_type"] = type(body.get("success")).__name__
        raise


def _classify_response(status, headers, body, now, request_kind):
    """Return validated outer data; never put a response body in exceptions or logs."""
    headers = {str(k).lower(): str(v) for k, v in headers.items()}
    if status == 401:
        raise AuthExpired("http_401")
    if status == 429:
        raise RiskBlocked("rate_limited", retry_after(headers.get("retry-after"), now))
    if status in {403, 461, 471}:
        raise RiskBlocked("verification_or_access_restriction")
    if status >= 500:
        raise NetworkFailure("server_error")
    if 300 <= status < 400:
        if "login" in headers.get("location", "").lower():
            raise AuthExpired("login_redirect")
        raise ProtocolError("unexpected_redirect")
    if status != 200 or not isinstance(body, dict):
        raise ProtocolError("unexpected_response_format")
    code = str(body.get("code", ""))
    message = str(body.get("msg", ""))
    if code in {"300011", "300012"} or any(s in message for s in [
        "访问受限", "安全验证", "请求频繁", "访问频繁",
        "账号异常", "操作异常", "行为异常", "环境异常", "异常操作",
    ]):
        raise RiskBlocked("platform_security_restriction")
    if request_kind == "auth_check" and code == "-104" and body.get("success") is False:
        raise ProtocolError("platform_business_error")
    if any(s in message for s in ["登录过期", "登录已过期", "未登录", "请登录", "登录失效"]):
        raise AuthExpired("session_expired")
    if ("xsec" in message.lower() or "链接" in message) and any(s in message for s in ["失效", "过期", "invalid", "expired"]):
        raise StaleLink("link_expired")
    if code in {"-510000", "-510001"}:
        raise Unavailable("note_unavailable")
    if body.get("success") is False:
        raise ProtocolError("platform_business_error")
    if body.get("success") is not True or not isinstance(body.get("data"), dict):
        raise ProtocolError("unexpected_response_format")
    return body["data"]


class MediaCrawlerAdapter:
    """Small vendored read-only MediaCrawler protocol, with a shared browser cookie jar.

    RequestGate owns every call. This adapter has NO retries or internal pagination.
    """

    def __init__(self, config, store, clock):
        self.config, self.store, self.clock = config, store, clock
        self.playwright = self.context = self.page = self.signer = None
        self.external_risk = False
        self.browser_phase = "startup"
        self.cookies = {}

    async def open(self):
        problems = live_dependencies()
        if problems:
            raise SetupError(" ".join(problems) + " 运行 python scripts/setup_live.py 安装。")
        from playwright.async_api import async_playwright
        from xhshow import Xhshow
        self.signer = Xhshow()
        profile = self.config.browser_profile
        profile.mkdir(parents=True, exist_ok=True, mode=0o700)
        restrict_permissions(profile, 0o700)
        self.playwright = await async_playwright().start()
        try:
            options = {"user_data_dir": str(profile), "headless": False, "chromium_sandbox": True}
            if self.config.browser_channel != "chromium":
                options["channel"] = self.config.browser_channel
            if self.config.browser_proxy_mode == "direct":
                options["args"] = ["--no-proxy-server"]
            self.context = await self.playwright.chromium.launch_persistent_context(**options)
            self.context.on("request", self._page_request)
            self.context.on("response", self._page_response)
            self.page = self.context.pages[0] if self.context.pages else await self.context.new_page()
            self.user_agent = await self.page.evaluate("navigator.userAgent")
            await self.sync_cookies()
        except RiskBlocked:
            await self.close()
            raise
        except Exception as exc:
            await self.close()
            raise SetupError("浏览器未能启动。检查 Chrome 安装、专用配置目录占用及图形桌面会话。") from exc

    def _page_request(self, request):
        # Count all browser page traffic separately, without recording URLs or headers.
        self.store.page_request(local_day(self.clock.now(), self.config.timezone))

    def _page_response(self, response):
        host = urlparse(response.url).hostname or ""
        if (host == "xiaohongshu.com" or host.endswith(".xiaohongshu.com")) and response.status in {403, 429, 461, 471}:
            self.external_risk = True
            record_restriction(self.config.state_dir, response, self.clock.now(), self.browser_phase)

    def _check_browser(self):
        if self.external_risk:
            raise RiskBlocked("browser_page_restricted", 7200)
        if not self.context or not self.page or self.page.is_closed():
            raise BrowserDisconnected("browser_disconnected")

    async def has_auth_credentials(self):
        """Local cookie inspection only; presence does not prove authentication."""
        await self.sync_cookies()
        return bool(self.cookies.get("web_session") and self.cookies.get("a1"))

    async def sync_cookies(self):
        self._check_browser()
        try:
            rows = await self.context.cookies(["https://www.xiaohongshu.com", "https://edith.xiaohongshu.com"])
            self.cookies = {row["name"]: row["value"] for row in rows}
        except Exception as exc:
            raise BrowserDisconnected("cookie_context_disconnected") from exc

    async def _request(self, kind, request):
        self._check_browser()
        await self.sync_cookies()
        if not self.cookies.get("web_session") or not self.cookies.get("a1"):
            raise AuthExpired("missing_session")
        cookie_string = "; ".join(k + "=" + v for k, v in self.cookies.items())
        # This code executes ONLY after RequestGate has slept and reserved the request.
        try:
            if request.method == "GET":
                signed = self.signer.sign_headers_get(uri=request.path, cookies=cookie_string, params=request.data)
            else:
                signed = self.signer.sign_headers_post(uri=request.path, cookies=cookie_string, payload=request.data)
        except Exception as exc:
            raise ProtocolError("signing_dependency_error", stage="signing") from exc
        if not all(signed.get(key) for key in ["x-s", "x-t", "x-s-common"]):
            raise ProtocolError("missing_signature_headers", stage="signing")
        url = "https://edith.xiaohongshu.com" + request.path
        headers = {**signed, "User-Agent": self.user_agent, "Accept": "application/json",
                   "Origin": "https://www.xiaohongshu.com", "Referer": "https://www.xiaohongshu.com/"}
        kwargs = {}
        if request.method == "GET" and request.data:
            url += "?" + "&".join(str(k) + "=" + quote(str(v), safe=",") for k, v in request.data.items())
        elif request.method == "POST":
            headers["Content-Type"] = "application/json;charset=UTF-8"
            kwargs["data"] = json.dumps(request.data, ensure_ascii=False, separators=(",", ":"))
        try:
            response = await self.context.request.fetch(url, method=request.method, headers=headers,
                                                       timeout=30000, max_retries=0, max_redirects=0, **kwargs)
        except Exception as exc:
            if self.external_risk:
                self._check_browser()
            if self.page.is_closed() or "TargetClosed" in type(exc).__name__:
                raise BrowserDisconnected("browser_disconnected") from exc
            record_network_failure(self.config.state_dir, kind, exc, self.clock.now())
            raise NetworkFailure("request_transport_error") from exc
        try:
            try:
                body = await response.json()
            except Exception:
                body = None
            return classify_response(response.status, response.headers, body, self.clock.now(), request_kind=kind)
        finally:
            await response.dispose()

    async def check_auth(self):
        previous = self.browser_phase
        self.browser_phase = "auth_check"
        try:
            data = await self._request("auth_check", auth_request())
            result = authenticated(data)
        finally:
            self.browser_phase = previous
        if result:
            self.browser_phase = "collection"
        return result

    async def search(self, keyword, page, search_id, sort):
        return await self._request("search", search_request(keyword, page, search_id, sort))

    async def detail(self, note_id, token, source):
        return await self._request("detail", detail_request(note_id, token, source))

    async def comments(self, note_id, token, cursor):
        return await self._request("comments", comments_request(note_id, token, cursor))

    async def show_login(self):
        self.browser_phase = "login_page"
        step = "打开小红书页面"
        try:
            self._check_browser()
            await self.page.goto("https://www.xiaohongshu.com/explore", wait_until="domcontentloaded", timeout=30000)
            self._check_browser()
            # Interact only with the platform's normal login UI. Never request SMS automatically.
            step = "查找登录入口"
            if not await self.page.locator(VISIBLE_LOGIN_PROMPT).count():
                button = self.page.get_by_text("登录", exact=True).filter(visible=True)
                if await button.count():
                    step = "点击登录按钮"
                    await button.first.click(timeout=5000)
            step = "将登录窗口置前"
            await self.page.bring_to_front()
        except RiskBlocked:
            raise
        except Exception as exc:
            if self.external_risk:
                self._check_browser()
            record_network_failure(self.config.state_dir, "login_page", exc, self.clock.now(), step=step)
            if isinstance(exc, BrowserDisconnected):
                raise
            raise NetworkFailure("login_page_unavailable") from exc

    async def login_candidate(self):
        self._check_browser()
        try:
            text = await self.page.locator("body").inner_text(timeout=3000)
            if any(term in text for term in [
                "请通过验证", "访问受限", "安全验证",
                "账号异常", "操作异常", "行为异常", "环境异常",
            ]):
                raise RiskBlocked("manual_verification_required")
            if await self.page.locator(VISIBLE_LOGIN_PROMPT).count():
                return False
            me = self.page.get_by_role("link", name="我", exact=True).filter(visible=True)
            has_profile = await me.evaluate_all(r"""links => links.some(link => {
                const profile = /^\/user\/profile\/([\w-]+)\/?$/.exec(link.pathname);
                return link.origin === location.origin && ["www.xiaohongshu.com", "xiaohongshu.com"].includes(link.hostname)
                    && profile && !["undefined", "null"].includes(profile[1]);
            })""")
            return has_profile and await self.has_auth_credentials()
        except (RiskBlocked, BrowserDisconnected):
            raise
        except Exception as exc:
            raise BrowserDisconnected("login_window_disconnected") from exc

    async def reopen(self):
        await self.close()
        await self.open()

    async def close(self):
        if self.context:
            try:
                await self.context.close()
            except Exception:
                pass
            self.context = None
        if self.playwright:
            try:
                await self.playwright.stop()
            except Exception:
                pass
            self.playwright = None

