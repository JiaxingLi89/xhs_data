"""Single-owner batch supervisor; cross-platform loopback IPC never bypasses budgets."""
from __future__ import annotations

import asyncio
import json
import os
import random
import secrets
import socket
from datetime import datetime
from zoneinfo import ZoneInfo

from .runtime import (Clock, is_within_active_hours, local_day,
                      next_active_window_start, next_midnight, restrict_permissions)

RESTART_REASONS = {'per_run_request_limit', 'per_run_note_limit',
                   'run_window_finished', 'daily_request_limit', 'daily_note_limit',
                   'outside_active_hours'}


def wake_existing(directory, command='wake'):
    if command not in {'wake', 'halt'}:
        raise ValueError(command)
    client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    client.settimeout(3)
    try:
        endpoint = json.loads((directory / 'batch-endpoint.json').read_text(encoding='utf-8'))
        port, token = endpoint['port'], endpoint['token']
        if type(port) is not int or not 1 <= port <= 65535 or not isinstance(token, str) or len(token) != 64:
            return False
        client.connect(('127.0.0.1', port))
        client.sendall((token + ' ' + command + '\n').encode('ascii'))
        reply = client.recv(4096).decode()
        if not reply:
            return False
        print(reply.strip())
        return True
    except (OSError, UnicodeError, ValueError, KeyError, TypeError):
        return False
    finally:
        client.close()


async def automatic_collect(config, store, command, collect, clock=None):
    clock = clock or Clock()
    wake = asyncio.Event()
    halted = asyncio.Event()
    state = {'state': 'running', 'pid': os.getpid(), 'last_reason': None, 'next_start_at': None}
    token = secrets.token_hex(32)

    def publish(**updates):
        state.update(updates)
        store.set('automatic_batches', dict(state))

    async def handle(reader, writer):
        try:
            request = await asyncio.wait_for(reader.readline(), 2)
            if secrets.compare_digest(request, (token + ' halt\n').encode('ascii')):
                halted.set()
                wake.set()
                reply = '已通知采集程序停止；不会再开始新批次。'
            elif not secrets.compare_digest(request, (token + ' wake\n').encode('ascii')):
                return
            elif state['state'] == 'waiting':
                wake.set()
                reply = '已请求立即继续；每日额度、活跃时段、请求间隔和异常暂停仍然有效。'
            else:
                reply = '采集程序正在运行，不会重复启动。'
            writer.write((reply + '\n').encode())
            await writer.drain()
        except (OSError, ValueError, asyncio.TimeoutError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    path = config.state_dir / 'batch-endpoint.json'
    temporary = path.with_suffix('.tmp')
    # Caller holds worker.lock. Only this owner publishes/removes the endpoint.
    server = await asyncio.start_server(handle, host='127.0.0.1', port=0, limit=256)
    try:
        temporary.write_text(json.dumps(dict(port=server.sockets[0].getsockname()[1], token=token)), encoding='utf-8')
        restrict_permissions(temporary, 0o600)
        os.replace(temporary, path)
        while True:
            wake.clear()
            halt = store.risk_halt_state()
            if halted.is_set() or halt:
                publish(last_reason='risk_halt:' + (halt or {}).get('reason', 'manual_account_warning'))
                print('存在平台风控停止记录，不再开始新批次。')
                break
            publish(state='running', next_start_at=None)
            reason = await collect(config, store, command)
            command = 'run'
            publish(last_reason=reason)
            if reason not in RESTART_REASONS:
                break
            now = clock.now()
            pacing = getattr(config, 'session_pacing', None)
            rest_bounds = ([m * 60 for m in pacing['break_minutes']] if pacing is not None
                           else config.batch_rest_seconds)
            rest_until = 0 if reason == 'outside_active_hours' else now + random.uniform(*rest_bounds)
            quota_until = 0
            day = local_day(now, config.timezone)
            if reason == 'daily_note_limit' or store.count_requests(day) >= config.daily_requests:
                quota_until = next_midnight(now, config.timezone)
            candidate_start = max(rest_until, quota_until, now)
            active_until = 0
            if config.active_hours is not None and not is_within_active_hours(candidate_start, config.active_hours, config.timezone):
                active_until = next_active_window_start(candidate_start, config.active_hours, config.timezone) + random.uniform(300, 1200)
            publish(state='waiting', next_start_at=max(rest_until, quota_until, active_until))
            print('本批已保存，自动继续时间：' + datetime.fromtimestamp(state['next_start_at'], ZoneInfo(config.timezone)).isoformat() + '；再次运行 run 可提前结束批次休息。')
            while True:
                if halted.is_set() or store.risk_halt_state():
                    break
                if wake.is_set():
                    wake.clear()
                    rest_until = clock.now()
                    publish(next_start_at=max(rest_until, quota_until, active_until))
                remaining = max(rest_until, quota_until, active_until) - clock.now()
                if remaining <= 0:
                    break
                sleeper = asyncio.create_task(clock.sleep(min(30, remaining)))
                waker = asyncio.create_task(wake.wait())
                try:
                    await asyncio.wait([sleeper, waker], return_when=asyncio.FIRST_COMPLETED)
                finally:
                    sleeper.cancel()
                    waker.cancel()
                    await asyncio.gather(sleeper, waker, return_exceptions=True)
    finally:
        server.close()
        await server.wait_closed()
        path.unlink(missing_ok=True)
        temporary.unlink(missing_ok=True)
        publish(state='stopped', next_start_at=None)
