from __future__ import annotations

import hashlib
import random
import math
from datetime import datetime
from zoneinfo import ZoneInfo

from .errors import (AuthExpired, BrowserDisconnected, NetworkFailure, ProtocolError,
                     RiskBlocked, StaleLink, StopRun, Unavailable)
from .runtime import is_within_active_hours, local_day, next_midnight


def pacing_interval(pacing, kind, rng=random):
    """Delay after a request of this kind: skewed towards the short end, occasional long pause."""
    low, high = pacing["interval_seconds"].get(kind) or pacing["interval_seconds"]["detail"]
    delay = low + (high - low) * rng.betavariate(1.6, 2.6)
    if rng.random() < pacing.get("long_pause_probability", 0):
        delay = max(delay, rng.uniform(*pacing["long_pause_seconds"]))
    return delay


class RequestGate:
    """One durable budget for every controlled request; signing happens inside operation."""

    def __init__(self, store, config, clock, progress=print):
        self.store, self.config, self.clock = store, config, clock
        self.progress = progress
        self.run_notes = set()
        self.run_requests = 0
        self.day = local_day(clock.now(), config.timezone)
        self.deadline = clock.now() + config.run_timeout_seconds
        self.session_request_cap = None
        pacing = getattr(config, "session_pacing", None)
        if pacing is not None and not config.continuous_daily:
            # One gate == one batch == one browsing session; the batch supervisor rests between them.
            self.deadline = min(self.deadline, clock.now() + random.uniform(*pacing["session_minutes"]) * 60)
            self.session_request_cap = random.randint(*pacing["requests_per_session"])
        if config.continuous_daily:
            self.deadline = float("inf")
        elif config.quota_mode == "daily":
            self.deadline = min(self.deadline, next_midnight(clock.now(), config.timezone))

    @property
    def request_limit(self):
        if self.session_request_cap is None:
            return self.config.requests_per_run
        return min(self.config.requests_per_run, self.session_request_cap)

    def next_interval(self, kind):
        pacing = getattr(self.config, "session_pacing", None)
        if pacing is None:
            return random.uniform(*self.config.request_interval_seconds)
        return pacing_interval(pacing, kind)

    def preflight(self):
        now = self.clock.now()
        self.store.touch_run(now)
        self.store.check_pause(now)
        if self.config.active_hours is not None and not is_within_active_hours(now, self.config.active_hours, self.config.timezone):
            raise StopRun("outside_active_hours")
        if self.config.continuous_daily:
            return  # The asynchronous request wait handles daily quota exhaustion.
        if now >= self.deadline or (self.config.quota_mode == "daily" and local_day(now, self.config.timezone) != self.day):
            raise StopRun("run_window_finished")
        if self.run_requests >= self.request_limit:
            raise StopRun("per_run_request_limit")
        self.store.check_request_budget(now, local_day(now, self.config.timezone), self.config)

    async def wait(self, kind="request"):
        labels = {"auth_check": "检查登录状态", "login_page": "打开登录页面",
                  "search": "搜索笔记", "detail": "获取笔记正文", "comments": "获取一级评论"}
        label = labels.get(kind, "执行下一次请求")
        while True:
            self.preflight()
            remaining = self.store.get("next_request_at", 0) - self.clock.now()
            if self.config.continuous_daily:
                now = self.clock.now()
                if self.store.count_requests(local_day(now, self.config.timezone)) >= self.config.daily_requests:
                    release = next_midnight(now, self.config.timezone)
                    expected = datetime.fromtimestamp(release, ZoneInfo(self.config.timezone))
                    self.progress("每日请求额度已用完；等待至%s（%s）自动继续，剩余约%d秒。等待期间不发送请求。" %
                                  (expected.isoformat(), self.config.timezone, math.ceil(release - now)))
                    await self.clock.sleep(min(30, release - now))
                    continue
            if remaining <= 0:
                return
            if self.clock.now() + remaining >= self.deadline:
                raise StopRun("run_window_finished")
            expected = datetime.fromtimestamp(self.clock.now() + remaining, ZoneInfo(self.config.timezone))
            if self.config.monthly_sampling is not None:
                from .monthly import progress_description
                status_text = progress_description(self.store) or ("数据库中按当前规则完成的笔记：%d篇。" % self.store.complete_count())
            else:
                status_text = "数据库中按当前规则完成的笔记：%d篇。" % self.store.complete_count()
            self.progress("当前步骤：等待%s；剩余约%d秒，预计%s（%s）继续。"
                          "这是程序设置的请求间隔，不是平台限流通知。"
                          "请求时间与配额已保存；%s"
                          "请保持浏览器与终端打开。" %
                          (label, math.ceil(remaining), expected.strftime("%H:%M:%S"),
                           self.config.timezone, status_text))
            await self.clock.sleep(min(30, remaining))

    async def call(self, kind, operation, note_id=None, key="", *, is_ready=None):
        self.preflight()
        if not self.config.continuous_daily and note_id and note_id not in self.run_notes and len(self.run_notes) >= self.config.notes_per_run:
            raise StopRun("per_run_note_limit")
        retry_key = "retry:" + hashlib.sha256((kind + ":" + (note_id or "") + ":" + key).encode()).hexdigest()
        if self.store.get(retry_key, 0) >= 2:
            self.store.pause(self.clock.now(), "network_retry_exhausted")
            raise StopRun("network_retry_exhausted")
        await self.wait(kind)
        # The login page can change during the request interval. Check locally
        # before reserving quota so a withdrawn login never counts as a request.
        if is_ready is not None:
            if not await is_ready():
                return False
            self.preflight()
        now = self.clock.now()
        interval = self.next_interval(kind)
        request_id = self.store.reserve_request(local_day(now, self.config.timezone), now, kind, note_id, self.config, now + interval)
        self.run_requests += 1
        if note_id:
            self.run_notes.add(note_id)
        try:
            result = await operation()
        except RiskBlocked as exc:
            self.store.finish_request(request_id, "risk")
            self.store.halt_for_risk(self.clock.now(), str(exc), self.clock.now() + exc.cooldown)
            raise
        except NetworkFailure:
            self.store.finish_request(request_id, "network")
            failures = self.store.get(retry_key, 0) + 1
            streak = self.store.get("network_streak", 0) + 1
            self.store.set(retry_key, failures)
            self.store.set("network_streak", streak)
            self.store.set("network_until", self.clock.now() + self.config.network_retry_seconds)
            if streak >= 3 or failures >= 2:
                self.store.pause(self.clock.now(), "network_retry_exhausted")
            raise
        except AuthExpired:
            self.store.finish_request(request_id, "auth_expired")
            raise
        except (Unavailable, StaleLink):
            self.store.finish_request(request_id, "unavailable")
            self.store.set("network_streak", 0)
            raise
        except ProtocolError as exc:
            exc.diagnostic.setdefault("stage", "request")
            exc.diagnostic.update(request_kind=kind, request_id=request_id)
            self.store.pause_protocol_error(self.clock.now(), exc.diagnostic, request_id=request_id)
            raise
        except BaseException:
            self.store.finish_request(request_id, "interrupted")
            raise
        self.store.finish_request(request_id, "ok")
        self.store.set(retry_key, 0)
        self.store.set("network_streak", 0)
        return result


class SessionManager:
    def __init__(self, adapter, gate, store, config, clock, notify=print):
        self.adapter, self.gate, self.store = adapter, gate, store
        self.config, self.clock, self.notify = config, clock, notify
        self.opened = False
        self.rebuilt = False
        self.auth_recoveries = 0

    async def open(self):
        self.gate.preflight()
        if not self.opened:
            await self.adapter.open()
            self.opened = True

    async def check(self, *, after_web_login=False):
        async def check_current_cookies():
            await self.adapter.sync_cookies()
            try:
                return await self.adapter.check_auth()
            except ProtocolError as exc:
                if after_web_login:
                    exc.diagnostic["web_login_observed"] = True
                raise

        is_ready = self.adapter.login_candidate if after_web_login else None
        return await self.gate.call("auth_check", check_current_cookies, is_ready=is_ready)

    async def ensure_ready(self, manual=False):
        self.gate.preflight()
        waiting_for_login = self.store.get("auth_waiting", False)
        if waiting_for_login and not manual:
            raise StopRun("waiting_for_login: run login")
        await self.open()
        if not waiting_for_login:
            for _ in range(2):
                if not await self.adapter.has_auth_credentials():
                    self.notify("未发现完整登录凭证，准备按现有限速打开登录页面。")
                    break
                try:
                    await self.check()
                    self.store.set("auth_waiting", False)
                    return
                except AuthExpired:
                    pass
        if self.auth_recoveries >= 1:
            self.store.set("auth_waiting", True)
            raise StopRun("login_failed_again")
        day = local_day(self.clock.now(), self.config.timezone)
        if not manual and self.store.get("auto_login_day") == day:
            self.store.set("auth_waiting", True)
            raise StopRun("automatic_login_limit")
        self.auth_recoveries += 1
        self.store.set("auth_waiting", True)  # Durable before opening UI, including crashes.
        if not manual:
            self.store.set("auto_login_day", day)
        await self.gate.call("login_page", self.adapter.show_login)
        await self._wait_for_web_login()
        with self.store.transaction():
            self.store.set("auth_waiting", False)
            self.store.event(self.clock.now(), "login_restored")
        self.notify("服务端已确认登录，继续原任务。")

    async def _wait_for_web_login(self):
        expires = min(self.clock.now() + self.config.login_wait_seconds, self.gate.deadline)
        self.notify(f"等待手机确认。请在专用浏览器中扫码并在手机上确认登录，最长等待 {self.config.login_wait_seconds} 秒。")
        while self.clock.now() < expires:
            self.gate.preflight()
            try:
                if await self.adapter.login_candidate():
                    self.notify("网页已显示登录，等待服务端校验。")
                    if await self.check(after_web_login=True):
                        return
                    self.notify("网页登录状态已变化，继续等待手机确认。")
            except RiskBlocked as exc:
                self.store.halt_for_risk(self.clock.now(), str(exc), self.clock.now() + exc.cooldown)
                raise
            except AuthExpired as exc:
                raise StopRun("login_not_confirmed") from exc
            await self.clock.sleep(max(0, min(3, expires - self.clock.now())))
        raise StopRun("login_wait_timeout")

    async def call(self, kind, operation, note_id=None, key=""):
        try:
            return await self.gate.call(kind, operation, note_id, key)
        except AuthExpired:
            await self.ensure_ready()
            try:
                return await self.gate.call(kind, operation, note_id, key)
            except AuthExpired:
                self.store.set("auth_waiting", True)
                raise StopRun("login_failed_again")
        except BrowserDisconnected:
            # Rebuild once; the failed request remains charged and backoff is retained.
            if not self.rebuilt:
                self.rebuilt = True
                await self.adapter.reopen()
                self.opened = True
            raise

    async def close(self):
        if self.opened:
            await self.adapter.close()
            self.opened = False

