import asyncio
import errno
import os
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from .errors import StopRun


def set_private_umask():
    if os.name != "nt":
        os.umask(0o077)


def restrict_permissions(path, mode):
    if os.name != "nt":
        os.chmod(path, mode)


@contextmanager
def keep_awake(progress=print):
    """Best-effort sleep inhibition on Windows; non-invasive no-op on POSIX."""
    setter = None
    previous = 0
    if os.name == "nt":
        try:
            import ctypes
            setter = ctypes.windll.kernel32.SetThreadExecutionState
            setter.argtypes = [ctypes.c_uint]
            setter.restype = ctypes.c_uint
            previous = setter(0x80000001)  # CONTINUOUS | SYSTEM_REQUIRED
        except (OSError, AttributeError):
            previous = 0
        if previous:
            progress("采集期间已阻止自动睡眠，屏幕可以熄灭；主动睡眠或合盖仍可能中断。")
        else:
            progress("未能启用防自动睡眠，请在采集期间保持电脑唤醒。")
    try:
        yield bool(previous)
    finally:
        if previous:
            try:
                if not setter(previous | 0x80000000):
                    progress("释放防睡眠请求失败；退出进程后 Windows 会自动释放。")
            except (OSError, AttributeError):
                pass


class Clock:
    def now(self):
        return time.time()

    async def sleep(self, seconds):
        await asyncio.sleep(seconds)


def local_day(timestamp, timezone="Asia/Shanghai"):
    return datetime.fromtimestamp(timestamp, ZoneInfo(timezone)).date().isoformat()


def next_midnight(timestamp, timezone):
    here = datetime.fromtimestamp(timestamp, ZoneInfo(timezone))
    tomorrow = here.date() + timedelta(days=1)
    return datetime(tomorrow.year, tomorrow.month, tomorrow.day, tzinfo=ZoneInfo(timezone)).timestamp()


def is_within_active_hours(timestamp, active_hours, timezone="Asia/Shanghai"):
    if not active_hours:
        return True
    start, end = active_hours
    here = datetime.fromtimestamp(timestamp, ZoneInfo(timezone))
    return start <= here.hour < end


def next_active_window_start(timestamp, active_hours, timezone="Asia/Shanghai"):
    if not active_hours or is_within_active_hours(timestamp, active_hours, timezone):
        return timestamp
    start, _ = active_hours
    tz = ZoneInfo(timezone)
    here = datetime.fromtimestamp(timestamp, tz)
    target_date = here.date() if here.hour < start else here.date() + timedelta(days=1)
    return datetime(target_date.year, target_date.month, target_date.day, start, tzinfo=tz).timestamp()


@contextmanager
def process_lock(directory):
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    restrict_permissions(directory, 0o700)
    fd = os.open(str(directory / "worker.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            if os.name == "nt":
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"0")
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                raise
            raise StopRun("another_process_is_running") from exc
        try:
            yield
        finally:
            if os.name == "nt":
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    finally:
        os.close(fd)
