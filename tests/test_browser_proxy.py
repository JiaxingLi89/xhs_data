import asyncio
import json
import os
import tempfile
import unittest
from functools import partial
from pathlib import Path
from unittest.mock import patch

from xhs_research.adapter import MediaCrawlerAdapter
from xhs_research.config import Config
from xhs_research.demo import FakeClock
from xhs_research.errors import SetupError
from xhs_research.store import Store


class BrowserProxyTests(unittest.IsolatedAsyncioTestCase):
    def test_old_configs_default_to_direct_and_mode_is_validated(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text("{}")
            self.assertEqual(Config.load(path).browser_proxy_mode, "direct")
            path.write_text(json.dumps({"browser_proxy_mode": "system"}))
            self.assertEqual(Config.load(path).browser_proxy_mode, "system")
            path.write_text(json.dumps({"browser_proxy_mode": "unknown"}))
            with self.assertRaises(SetupError):
                Config.load(path)

    @unittest.skipUnless(os.environ.get("XHS_TEST_LOCAL_CHROME") == "1", "opt-in loopback test with installed Chrome")
    async def test_page_and_api_with_unreachable_proxy(self):
        from playwright.async_api import BrowserType

        async def serve(reader, writer, *, status, body):
            try:
                await reader.readuntil(b"\r\n\r\n")
                headers = f"HTTP/1.1 {status}\r\nContent-Type: text/plain\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n"
                writer.write(headers.encode("ascii") + body)
                await writer.drain()
            except (asyncio.IncompleteReadError, ConnectionError):
                pass
            finally:
                writer.close()

        origin = partial(serve, status="200 OK", body=b"ok")
        reject = partial(serve, status="502 Bad Gateway", body=b"proxy offline")
        launch = BrowserType.launch_persistent_context
        async with await asyncio.start_server(origin, "127.0.0.1", 0) as server, \
                   await asyncio.start_server(reject, "127.0.0.1", 0) as failed_proxy:
            url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            with tempfile.TemporaryDirectory() as directory:
                proxy = f"http://127.0.0.1:{failed_proxy.sockets[0].getsockname()[1]}"
                env = {key: proxy for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                                               "http_proxy", "https_proxy", "all_proxy")}
                env.update(NO_PROXY="", no_proxy="")

                async def launch_with_proxy(browser, **options):
                    # Force loopback through the broken proxy unless the application's
                    # direct flag takes precedence. Only this temporary browser is affected.
                    options["headless"] = True
                    options.setdefault("args", []).extend([
                        f"--proxy-server={proxy}", "--proxy-bypass-list=<-loopback>",
                        "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
                    ])
                    return await launch(browser, **options)

                with patch.dict(os.environ, env), patch.object(BrowserType, "launch_persistent_context", launch_with_proxy):
                    for mode in ("system", "direct"):
                        with self.subTest(mode=mode):
                            config = Config(root=Path(directory) / mode, browser_proxy_mode=mode)
                            store = Store(config.state_dir)
                            adapter = MediaCrawlerAdapter(config, store, FakeClock())
                            try:
                                if mode == "direct":
                                    failed_proxy.close()
                                    await failed_proxy.wait_closed()
                                await adapter.open()
                                page = await adapter.page.goto(url + "/login", timeout=5000)
                                if mode == "system":
                                    self.assertEqual((page.status, await page.text()), (502, "proxy offline"))
                                else:
                                    self.assertEqual((page.status, await page.text()), (200, "ok"))
                                response = await adapter.context.request.fetch(url + "/api", timeout=5000, max_retries=0)
                                self.assertEqual(await response.text(), "ok")
                                await response.dispose()
                            finally:
                                await adapter.close()
                                store.close()
