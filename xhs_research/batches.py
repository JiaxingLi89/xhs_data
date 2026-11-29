"""Single-owner batch supervisor; local IPC never bypasses request budgets."""
import asyncio
import os
import random
import socket
from datetime import datetime
from zoneinfo import ZoneInfo

from .runtime import Clock, next_midnight, local_day

RESTART_REASONS = {'per_run_request_limit', 'per_run_note_limit',
                   'run_window_finished', 'daily_request_limit', 'daily_note_limit'}


def wake_existing(directory):
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(3)
    try:
        client.connect(str(directory / 'batch.sock'))
        client.sendall(b'wake\n')
        reply = client.recv(4096).decode()
        if not reply:
            return False
        print(reply.strip())
        return True
    except (OSError, UnicodeError):
        return False
    finally:
        client.close()


async def automatic_collect(config, store, command, collect, clock=None):
    clock = clock or Clock()
    wake = asyncio.Event()
    state = {'state': 'running', 'pid': os.getpid(), 'last_reason': None, 'next_start_at': None}

    def publish(**updates):
        state.update(updates)
        store.set('automatic_batches', dict(state))

    async def handle(reader, writer):
        try:
            request = await asyncio.wait_for(reader.readline(), 2)
            if request == b'wake\n' and state['state'] == 'waiting':
                wake.set()
                reply = '已请求立即继续；每日额度、请求间隔和异常暂停仍然有效。'
            else:
                reply = '采集程序正在运行，不会重复启动。'
            writer.write((reply + '\n').encode())
            await writer.drain()
        except (OSError, asyncio.TimeoutError):
            pass
        finally:
            writer.close()
            await writer.wait_closed()

    path = config.state_dir / 'batch.sock'
    # Caller holds worker.lock, so only this owner may remove a stale socket.
    path.unlink(missing_ok=True)
    server = await asyncio.start_unix_server(handle, path=str(path))
    os.chmod(path, 0o600)
    try:
        while True:
            wake.clear()
            publish(state='running', next_start_at=None)
            reason = await collect(config, store, command)
            command = 'run'
            publish(last_reason=reason)
            if reason not in RESTART_REASONS:
                break
            rest_until = clock.now() + random.uniform(*config.batch_rest_seconds)
            quota_until = 0
            day = local_day(clock.now(), config.timezone)
            if reason == 'daily_note_limit' or store.count_requests(day) >= config.daily_requests:
                quota_until = next_midnight(clock.now(), config.timezone)
            publish(state='waiting', next_start_at=max(rest_until, quota_until))
            print('本批已保存，自动继续时间：' + datetime.fromtimestamp(state['next_start_at'], ZoneInfo(config.timezone)).isoformat() + '；再次运行 run 可提前结束批次休息。')
            while True:
                if wake.is_set():
                    wake.clear()
                    rest_until = clock.now()
                    publish(next_start_at=max(rest_until, quota_until))
                remaining = max(rest_until, quota_until) - clock.now()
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
        publish(state='stopped', next_start_at=None)
