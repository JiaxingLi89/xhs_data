import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from xhs_research.adapter import MediaCrawlerAdapter
from xhs_research.config import Config
from xhs_research.control import RequestGate, SessionManager
from xhs_research.demo import FakeClock
from xhs_research.errors import RiskBlocked
from xhs_research.store import Store


LOGIN_HTML = """
<!doctype html><meta charset="utf-8">
<button hidden>登录</button>
<button onclick="document.querySelector('.login-container').hidden = false">登录</button>
<div class="login-container" hidden><img class="qrcode-img" width="80" height="80" alt="扫码登录"></div>
<a id="me" href="/user/profile/local-user?from=nav" hidden>我</a>
<script>document.cookie = "web_session=guest; domain=xiaohongshu.com; path=/; secure";</script>
"""


@unittest.skipUnless(os.environ.get("XHS_TEST_LOCAL_CHROME") == "1", "opt-in local Chrome login test")
class BrowserLoginTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from playwright.async_api import async_playwright

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config = Config(root=Path(directory.name), request_interval_seconds=[120, 120])
        self.store = Store(self.config.state_dir)
        self.addCleanup(self.store.close)
        self.clock = FakeClock()
        self.adapter = MediaCrawlerAdapter(self.config, self.store, self.clock)
        driver = await async_playwright().start()
        self.addAsyncCleanup(driver.stop)
        browser = await driver.chromium.launch(channel="chrome", headless=True, chromium_sandbox=True,
                                               args=["--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND"])
        self.addAsyncCleanup(browser.close)
        context = await browser.new_context(service_workers="block")
        self.addAsyncCleanup(context.close)

        async def local_page(route):
            if route.request.url == "https://www.xiaohongshu.com/explore":
                await route.fulfill(content_type="text/html; charset=utf-8", body=LOGIN_HTML)
            else:
                await route.abort()

        await context.route("**/*", local_page)
        await context.add_cookies([{"name": name, "value": "previous", "domain": ".xiaohongshu.com", "path": "/"}
                                   for name in ("a1", "web_session")])
        self.adapter.context = context
        self.page = self.adapter.page = await context.new_page()
        self.adapter.check_auth = AsyncMock(return_value=True)

    async def test_guest_cookie_during_scan_then_one_confirmation(self):
        self.store.set("auth_waiting", True)
        messages = []
        gate = RequestGate(self.store, self.config, self.clock, messages.append)
        session = SessionManager(self.adapter, gate, self.store, self.config, self.clock, messages.append)
        session.opened = True
        start = self.clock.now()
        sleep = self.clock.sleep

        async def confirm_on_phone(seconds):
            await sleep(seconds)
            if self.clock.now() - start == 303:
                self.assertTrue(await self.page.locator(".qrcode-img").is_visible())
                self.assertFalse(await self.page.locator("#me").is_visible())
                self.assertTrue(await self.adapter.has_auth_credentials())
                self.assertEqual(self.adapter.cookies["web_session"], "guest")
                self.adapter.check_auth.assert_not_awaited()
                self.assertEqual(gate.run_requests, 1)
                await self.page.evaluate("""() => {
                    document.querySelector('.login-container').hidden = true;
                    document.getElementById('me').hidden = false;
                }""")

        self.clock.sleep = confirm_on_phone
        await session.ensure_ready(manual=True)
        self.assertEqual(self.clock.now() - start, 303)
        self.adapter.check_auth.assert_awaited_once()
        self.assertEqual([tuple(r) for r in self.store.db.execute("SELECT kind,outcome FROM requests ORDER BY id")],
                         [("login_page", "ok"), ("auth_check", "ok")])
        self.assertFalse(self.store.get("auth_waiting"))
        self.assertTrue(any("等待手机确认" in line for line in messages))
        self.assertTrue(any("网页已显示登录，等待服务端校验" in line for line in messages))

    async def test_visible_prompt_profile_link_and_local_credentials(self):
        await self.adapter.show_login()
        me = '<a href="/user/profile/local-user?from=nav">我</a>'
        cases = [
            ('<div class="login-container">登录</div>' + me, False),
            ('<img class="qrcode-img" width="80" height="80">' + me, False),
            ('<div hidden>' + me + '</div>', False),
            ('<a href="/user/profile/local-user">我的收藏</a>', False),
            ('<a href="/user/profile/?from=nav">我</a>', False),
            ('<a href="/user/profile/undefined">我</a>', False),
            ('<a href="https://example.org/user/profile/local-user">我</a>', False),
            ('<div class="login-container" hidden></div>' + me, True),
        ]
        for html, expected in cases:
            with self.subTest(html=html):
                await self.page.set_content(html)
                self.assertIs(await self.adapter.login_candidate(), expected)
        await self.adapter.context.clear_cookies(name="a1")
        self.assertFalse(await self.adapter.login_candidate())
        await self.page.set_content('<div class="login-container">安全验证</div>' + me)
        with self.assertRaisesRegex(RiskBlocked, "manual_verification_required"):
            await self.adapter.login_candidate()
