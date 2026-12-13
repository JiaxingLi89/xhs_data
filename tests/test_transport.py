import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlparse

from xhs_research import cli
from xhs_research.adapter import MediaCrawlerAdapter
from xhs_research.config import Config
from xhs_research.control import RequestGate, SessionManager
from xhs_research.demo import DemoAdapter, FakeClock
from xhs_research.errors import NetworkFailure, ProtocolError, RiskBlocked
from xhs_research.store import Store


class Response:
    status = 200
    headers = {}

    def __init__(self, data):
        self.data = data
        self.disposed = False

    async def json(self):
        return self.data

    async def dispose(self):
        self.disposed = True


class BrowserRequest:
    def __init__(self):
        self.calls = []
        self.response = Response({"success": True, "data": {"result": {"success": True}}})

    async def fetch(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.response


class Context:
    def __init__(self):
        self.request = BrowserRequest()
        self.session = "old-session"

    async def cookies(self, urls):
        return [{"name": "web_session", "value": self.session}, {"name": "a1", "value": "device-cookie"}]


class Page:
    def is_closed(self):
        return False


class Signer:
    def __init__(self, clock):
        self.clock = clock
        self.calls = []

    def sign(self, **kwargs):
        self.calls.append((self.clock.now(), kwargs))
        return {"x-s": "signature", "x-t": str(self.clock.now()), "x-s-common": "common"}

    sign_headers_get = sign
    sign_headers_post = sign


class TransportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.config = Config(root=Path(self.temp.name), request_interval_seconds=[120, 120])
        self.clock = FakeClock()
        self.store = Store(self.config.state_dir)
        self.adapter = MediaCrawlerAdapter(self.config, self.store, self.clock)
        self.adapter.context = Context()
        self.adapter.page = Page()
        self.adapter.signer = Signer(self.clock)
        self.adapter.user_agent = "ActualBrowser/123"
        self.gate = RequestGate(self.store, self.config, self.clock, lambda *_: None)

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    async def test_login_proxy_failure_reports_the_step_and_preserves_backoff(self):
        self.adapter.context.session = ""
        self.adapter.page.goto = AsyncMock(side_effect=RuntimeError(
            "Page.goto: net::ERR_PROXY_CONNECTION_FAILED at https://example.org/?token=SECRET\nCall log: SECRET"))
        session = SessionManager(self.adapter, self.gate, self.store, self.config, self.clock, lambda *_: None)
        session.opened = True
        output = io.StringIO()
        with redirect_stderr(output), self.assertRaises(NetworkFailure):
            await session.ensure_ready(manual=True)
        content = (self.config.state_dir / "browser-diagnostics.jsonl").read_text()
        row = json.loads(content)
        self.assertEqual(row["event"], "login_page_failed")
        self.assertEqual(row["step"], "打开小红书页面")
        self.assertEqual(row["code"], "ERR_PROXY_CONNECTION_FAILED")
        self.assertIn("Chrome 无法连接到代理", output.getvalue())
        for secret in ("SECRET", "example.org", "?token"):
            self.assertNotIn(secret, content + output.getvalue())
        self.assertTrue(self.store.get("auth_waiting"))
        self.assertGreater(self.store.get("network_until"), self.clock.now())
        self.assertEqual([tuple(r) for r in self.store.db.execute("SELECT kind,outcome FROM requests")],
                         [("login_page", "network")])

    async def test_login_navigation_error_after_restriction_keeps_risk_pause(self):
        async def restricted(*args, **kwargs):
            self.adapter.external_risk = True
            raise RuntimeError("Page.goto: net::ERR_ABORTED")
        self.adapter.page.goto = restricted
        with self.assertRaisesRegex(RiskBlocked, "browser_page_restricted"):
            await self.gate.call("login_page", self.adapter.show_login)
        self.assertEqual(self.store.get("pause")["reason"], "browser_page_restricted")
        self.assertFalse((self.config.state_dir / "browser-diagnostics.jsonl").exists())

    async def test_api_dns_failure_records_kind_and_keeps_backoff(self):
        self.adapter.context.request.fetch = AsyncMock(side_effect=RuntimeError(
            "APIRequestContext.fetch: getaddrinfo ENOTFOUND private-host\nCall log:\n - Cookie: SECRET"))
        output = io.StringIO()
        with redirect_stderr(output), self.assertRaises(NetworkFailure):
            await self.gate.call("comments", lambda: self.adapter.comments("n", "SECRET_TOKEN", ""))
        content = (self.config.state_dir / "browser-diagnostics.jsonl").read_text()
        row = json.loads(content)
        self.assertEqual((row["event"], row["request_kind"], row["code"]),
                         ("api_request_failed", "comments", "ENOTFOUND"))
        self.assertIn("DNS", output.getvalue())
        for secret in ("private-host", "SECRET", "Cookie"):
            self.assertNotIn(secret, content + output.getvalue())
        self.assertEqual(self.store.get("network_until"), self.clock.now() + self.config.network_retry_seconds)
        self.assertIsNone(self.store.get("pause"))
        self.assertEqual(self.store.db.execute("SELECT outcome FROM requests").fetchone()[0], "network")
        self.adapter.context.request.fetch.assert_awaited_once()

    async def test_auth_business_failure_then_zero_request_restart(self):
        self.clock.timestamp = 1796309584.156062
        self.store.db.execute("INSERT INTO requests(id,day,at,kind,outcome) VALUES(2707,?,?,?,?)",
                              ("2026-12-03", self.clock.now() - 124, "login_page", "ok"))
        self.adapter.open = AsyncMock()
        self.adapter.context.request.response = Response({"success": False, "code": -104, "data": {}, "msg": "SECRET"})
        expected = "登录校验未通过（auth_check，HTTP 200，小红书业务码 -104）"
        with patch.object(cli, "Clock", return_value=self.clock), patch.object(cli, "MediaCrawlerAdapter", return_value=self.adapter):
            first = io.StringIO()
            with redirect_stdout(first):
                await cli.collect(self.config, self.store, "login")
            self.assertIn(expected, first.getvalue())
            self.assertIn("受控请求 1 次", first.getvalue())
            self.assertNotIn("SECRET", first.getvalue())
            self.assertEqual(self.store.get("last_protocol_error")["request_id"], 2708)
            self.store.close()
            self.store = Store(self.config.state_dir)
            self.clock.timestamp += 12 * 3600
            restarted = io.StringIO()
            with redirect_stdout(restarted):
                reason = await cli.collect(self.config, self.store, "run")
        self.assertEqual(reason, "paused:protocol_error")
        summary = next(line for line in restarted.getvalue().splitlines() if line.startswith("本批结束"))
        for detail in (expected, "受控请求 0 次", "2026-12-03 22:53:04+08:00", "本批在发送受控请求前停止"):
            self.assertIn(detail, summary)
        self.adapter.open.assert_awaited_once()
        self.assertEqual(self.store.db.execute("SELECT max(id) FROM requests").fetchone()[0], 2708)
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM events WHERE code='protocol_error'").fetchone()[0], 1)

    def test_legacy_pause_uses_only_diagnostics_from_the_same_incident(self):
        now = self.clock.now()
        self.store.set("last_protocol_error", {"at": now, "code": "platform_business_error", "stage": "response",
                                               "request_kind": "auth_check", "http_status": 200, "platform_code": "-104"})
        self.store.pause(now + 0.01, "protocol_error")
        self.assertIn("小红书业务码 -104", cli.saved_protocol_pause_description(self.store, self.config))
        self.store.resume(now + 30)
        self.store.pause(now + 60, "protocol_error")
        message = cli.saved_protocol_pause_description(self.store, self.config)
        self.assertIn("缺少原始错误诊断", message)
        self.assertNotIn("-104", message)

    async def test_rejection_after_web_login_records_observation_and_stops(self):
        self.store.set("auth_waiting", True)
        self.adapter.open = AsyncMock()
        self.adapter.show_login = AsyncMock()
        self.adapter.login_candidate = AsyncMock(return_value=True)
        self.adapter.context.request.response = Response({"success": False, "code": -104, "data": {}, "msg": "请登录 SECRET"})
        output = io.StringIO()
        with patch.object(cli, "Clock", return_value=self.clock), patch.object(cli, "notify"), \
                patch.object(cli, "MediaCrawlerAdapter", return_value=self.adapter), redirect_stdout(output):
            await cli.collect(self.config, self.store, "login")
        diagnostic = self.store.get("last_protocol_error")
        self.assertIs(diagnostic["web_login_observed"], True)
        self.assertEqual(diagnostic["platform_code"], "-104")
        summary = "网页已显示登录。登录校验未通过（auth_check，HTTP 200，小红书业务码 -104）"
        self.assertIn(summary, output.getvalue())
        self.assertIn(summary, cli.saved_protocol_pause_description(self.store, self.config))
        self.assertNotIn("SECRET", output.getvalue())
        self.assertEqual(self.store.get("pause")["reason"], "protocol_error")
        self.assertTrue(self.store.get("auth_waiting"))
        self.assertEqual([tuple(r) for r in self.store.db.execute("SELECT kind,outcome FROM requests ORDER BY id")],
                         [("login_page", "ok"), ("auth_check", "protocol_error")])

    async def test_business_error_records_safe_diagnostics_once(self):
        self.adapter.context.request.response = Response({
            "success": False, "code": -123, "msg": "SECRET_COOKIE",
            "data": None, "token": "SECRET_TOKEN"})
        with self.assertRaises(ProtocolError):
            await self.gate.call("comments", self.adapter.check_auth)
        diagnostic = self.store.get("last_protocol_error")
        self.assertEqual(diagnostic["code"], "platform_business_error")
        self.assertEqual(diagnostic["platform_code"], "-123")
        self.assertEqual(diagnostic["http_status"], 200)
        self.assertEqual(diagnostic["request_kind"], "comments")
        self.assertNotIn("SECRET", json.dumps(diagnostic))
        self.store.pause(self.clock.now(), "protocol_error")
        self.store.pause(self.clock.now(), "protocol_error")
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM events").fetchone()[0], 1)
        self.store.resume(self.clock.now())
        self.store.pause(self.clock.now(), "protocol_error")
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM events WHERE code='protocol_error'").fetchone()[0], 2)

    async def test_non_json_and_signing_failures_are_distinct(self):
        self.adapter.context.request.response = Response("SECRET_HTML")
        with self.assertRaises(ProtocolError) as caught:
            await self.gate.call("comments", self.adapter.check_auth)
        self.assertEqual(caught.exception.diagnostic["code"], "unexpected_response_format")
        self.assertEqual(caught.exception.diagnostic["stage"], "response")
        self.store.resume(self.clock.now())
        def broken(**kwargs):
            raise ValueError("SECRET_COOKIE")
        self.adapter.signer.sign_headers_get = broken
        with self.assertRaises(ProtocolError) as caught:
            await self.gate.call("auth_check", self.adapter.check_auth)
        self.assertEqual(caught.exception.diagnostic["stage"], "signing")
        self.assertNotIn("SECRET", json.dumps(self.store.get("last_protocol_error")))

    async def test_credential_inspection_is_local_and_requires_session_and_device(self):
        self.assertTrue(await self.adapter.has_auth_credentials())
        self.adapter.context.session = ""
        self.assertFalse(await self.adapter.has_auth_credentials())
        self.assertEqual(self.adapter.context.request.calls, [])
        self.assertEqual(self.adapter.signer.calls, [])

    async def test_real_transport_reads_rotated_cookie_and_signs_after_wait(self):
        await self.gate.call("auth_check", self.adapter.check_auth)
        first = self.clock.now()
        self.adapter.context.session = "new-session"
        await self.gate.call("auth_check", self.adapter.check_auth)
        signed_at, signed_args = self.adapter.signer.calls[-1]
        self.assertGreaterEqual(signed_at, first + 120)
        self.assertIn("new-session", signed_args["cookies"])
        self.assertNotIn("old-session", signed_args["cookies"])
        _, options = self.adapter.context.request.calls[-1]
        self.assertEqual(options["max_retries"], 0)
        self.assertEqual(options["max_redirects"], 0)
        self.assertEqual(options["headers"]["User-Agent"], "ActualBrowser/123")
        self.assertTrue(self.adapter.context.request.response.disposed)

    async def test_signed_post_payload_and_transmitted_body_are_identical(self):
        self.adapter.context.request.response = Response({"success": True, "data": {"items": [], "has_more": False}})
        await self.gate.call("search", lambda: self.adapter.search("母乳 空格", 1, "session", "general"))
        _, signing = self.adapter.signer.calls[-1]
        _, transport = self.adapter.context.request.calls[-1]
        self.assertEqual(json.loads(transport["data"]), signing["payload"])
        self.assertEqual(signing["payload"]["page_size"], 20)

    async def test_query_token_is_encoded_without_changing_signed_value(self):
        self.adapter.context.request.response = Response({"success": True, "data": {"comments": [], "has_more": False}})
        await self.gate.call("comments", lambda: self.adapter.comments("note", "a+/= token", "cursor+1"), "note")
        url, _ = self.adapter.context.request.calls[-1]
        query = parse_qs(urlparse(url).query)
        self.assertEqual(query["xsec_token"], ["a+/= token"])
        self.assertEqual(query["cursor"], ["cursor+1"])

    async def test_http_200_security_error_uses_global_pause(self):
        for code, msg in [(300011, "secret server detail"), (-104, "安全验证 secret server detail")]:
            with self.subTest(code=code):
                self.adapter.context.request.response = Response({"code": code, "success": False, "msg": msg})
                with self.assertRaises(RiskBlocked):
                    await self.gate.call("auth_check", self.adapter.check_auth)
                self.assertEqual(self.store.get("pause")["reason"], "platform_security_restriction")
                self.assertTrue(self.adapter.context.request.response.disposed)
                self.assertNotIn("secret server detail", str(self.store.status(self.gate.day)))
                self.store.resume(self.clock.now(), acknowledge_risk=True)

    async def test_dom_challenge_during_login_is_persistently_paused(self):
        adapter = DemoAdapter(self.clock, authenticated=False)
        async def challenge():
            raise RiskBlocked("manual_verification_required")
        adapter.login_candidate = challenge
        session = SessionManager(adapter, self.gate, self.store, self.config, self.clock, lambda *_: None)
        with self.assertRaises(RiskBlocked):
            await session.ensure_ready()
        self.assertEqual(self.store.get("pause")["reason"], "manual_verification_required")
        self.assertTrue(self.store.get("auth_waiting"))

    async def test_challenge_at_end_of_interval_pauses_before_reserving_auth_check(self):
        self.store.set("auth_waiting", True)
        adapter = DemoAdapter(self.clock)
        adapter.login_candidate = AsyncMock(side_effect=[True, RiskBlocked("manual_verification_required")])
        session = SessionManager(adapter, self.gate, self.store, self.config, self.clock, lambda *_: None)
        with self.assertRaises(RiskBlocked):
            await session.ensure_ready(manual=True)
        self.assertEqual(self.store.get("pause")["reason"], "manual_verification_required")
        self.assertTrue(self.store.get("auth_waiting"))
        self.assertEqual([tuple(r) for r in self.store.db.execute("SELECT kind,outcome FROM requests")],
                         [("login_page", "ok")])

    async def test_exact_comment_limit_on_final_page_is_not_marked_truncated(self):
        self.store.register_keywords(self.config)
        self.store.add_search_page(self.store.next_keyword(self.config), [{"id": "n", "token": "x", "source": "pc_search"}], False, self.clock.now(), "v")
        self.store.save_comments_page("n", "", "", [{"id": "c%d" % n, "content": "text"} for n in range(50)], False, self.clock.now(), self.config)
        row = self.store.db.execute("SELECT state,reason FROM notes WHERE note_id='n'").fetchone()
        self.assertEqual(tuple(row), ("complete", "exhausted"))


if __name__ == "__main__":
    unittest.main()

