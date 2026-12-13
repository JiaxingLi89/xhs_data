from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, fields
from pathlib import Path
from zoneinfo import ZoneInfo

from .errors import SetupError


PACING_KINDS = ("search", "detail", "comments")


def _range(value, low, name, *, integer=False):
    if (not isinstance(value, list) or len(value) != 2
            or any(type(v) not in ((int,) if integer else (int, float)) for v in value)
            or not low <= value[0] <= value[1]):
        raise ValueError("session_pacing." + name)


def validate_session_pacing(pacing):
    allowed = {"session_minutes", "requests_per_session", "break_minutes", "interval_seconds",
               "long_pause_probability", "long_pause_seconds"}
    if not isinstance(pacing, dict) or set(pacing) - allowed:
        raise ValueError("session_pacing keys")
    _range(pacing.get("session_minutes"), 5, "session_minutes")
    _range(pacing.get("requests_per_session"), 1, "requests_per_session", integer=True)
    _range(pacing.get("break_minutes"), 30, "break_minutes")
    intervals = pacing.get("interval_seconds")
    if not isinstance(intervals, dict) or set(intervals) != set(PACING_KINDS):
        raise ValueError("session_pacing.interval_seconds")
    for kind in PACING_KINDS:
        # Hard floor: never closer than 10 seconds, whatever the configuration says.
        _range(intervals[kind], 10, "interval_seconds." + kind)
    probability = pacing.get("long_pause_probability", 0)
    if type(probability) not in (int, float) or not 0 <= probability <= 1:
        raise ValueError("session_pacing.long_pause_probability")
    if probability:
        _range(pacing.get("long_pause_seconds"), 10, "long_pause_seconds")


@dataclass
class Config:
    keywords: list = field(default_factory=lambda: ["母乳喂养"])
    sort: str = "general"
    timezone: str = "Asia/Shanghai"
    stage: str = "pilot"
    target_notes: int = 1500
    pilot_notes: int = 50
    reviewed_notes: int = 0
    daily_notes_pilot: int = 5
    daily_notes_formal: int = 10
    daily_requests_pilot: int = 300
    daily_requests_formal: int = 300
    quota_mode: str = "daily"
    continuous_daily: bool = False
    auto_restart_batches: bool = False
    batch_rest_seconds: list = field(default_factory=lambda: [9000, 10800])
    requests_per_run: int = 30
    rolling_requests_limit: int = 3000
    notes_per_run: int = 5
    request_interval_seconds: list = field(default_factory=lambda: [120, 300])
    comments_per_note: int | None = None
    max_comment_pages: int | None = None
    candidate_low_watermark: int = 20
    network_retry_seconds: int = 900
    login_wait_seconds: int = 600
    run_timeout_seconds: int = 14400
    browser_channel: str = "chrome"
    data_dir: str = "data"
    export_dir: str = "exports"
    total_research_path: str | None = None
    root: Path = field(default_factory=Path.cwd, repr=False)
    browser_proxy_mode: str = "direct"
    monthly_sampling: dict | None = None
    active_hours: list | None = None
    # Sampling cap: after N comment pages a note is complete with stop_reason comment_cap.
    # Unlike max_comment_pages (a safety limit -> needs_review), this is a planned truncation.
    comment_pages_per_note: int | None = None
    # Session-style rhythm; None keeps the uniform request_interval_seconds behaviour.
    session_pacing: dict | None = None

    @classmethod
    def load(cls, path):
        path = Path(path).resolve()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            allowed = {f.name for f in fields(cls)} - {"root"}
            if not isinstance(data, dict) or set(data) - allowed:
                raise ValueError("unknown config keys")
            obj = cls(**data, root=path.parent)
            obj.validate()
            return obj
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise SetupError("配置文件无效，请检查 config.json 的字段和值。") from exc

    def validate(self):
        if self.monthly_sampling is not None:
            from .monthly import validate_policy
            validate_policy(self.monthly_sampling)
        if type(self.auto_restart_batches) is not bool or (self.auto_restart_batches and (self.continuous_daily or self.quota_mode != "daily")):
            raise ValueError("auto_restart_batches requires non-continuous daily mode")
        if self.auto_restart_batches and self.active_hours is None:
            # No unattended round-the-clock loop: automatic batches need a daytime window.
            raise ValueError("auto_restart_batches requires active_hours")
        bounds = self.batch_rest_seconds
        if not isinstance(bounds, list) or len(bounds) != 2 or any(type(v) is not int for v in bounds) or not 1 <= bounds[0] <= bounds[1]:
            raise ValueError("batch_rest_seconds")
        if type(self.continuous_daily) is not bool or (self.continuous_daily and self.quota_mode != "daily"):
            raise ValueError("continuous_daily requires daily quota mode")
        if self.quota_mode not in {"daily", "rolling"}:
            raise ValueError("quota_mode")
        if self.stage not in {"pilot", "formal"}:
            raise ValueError("stage")
        if self.sort not in {"general", "time_descending", "popularity_descending"}:
            raise ValueError("sort")
        if not isinstance(self.keywords, list) or not self.keywords or any(
            not isinstance(k, str) or not k.strip() or len(k) > 200 for k in self.keywords
        ):
            raise ValueError("keywords")
        self.keywords = list(dict.fromkeys(k.strip() for k in self.keywords))
        ZoneInfo(self.timezone)
        for name in ["target_notes", "pilot_notes", "daily_notes_pilot", "daily_notes_formal",
                     "daily_requests_pilot", "daily_requests_formal", "notes_per_run",
                     "requests_per_run", "rolling_requests_limit",
                     "comments_per_note", "max_comment_pages", "candidate_low_watermark",
                     "network_retry_seconds", "login_wait_seconds", "run_timeout_seconds"]:
            value = getattr(self, name)
            if name in {"daily_notes_pilot", "daily_notes_formal", "comments_per_note", "max_comment_pages"} and value is None:
                continue
            if type(value) is not int or value < 1:
                raise ValueError(name)
        if type(self.reviewed_notes) is not int or self.reviewed_notes < 0:
            raise ValueError("reviewed_notes")
        bounds = self.request_interval_seconds
        if not isinstance(bounds, list) or len(bounds) != 2 or any(type(v) is not int for v in bounds):
            raise ValueError("interval")
        if not 120 <= bounds[0] <= bounds[1] or self.network_retry_seconds < 900:
            raise ValueError("minimum delay")
        if self.active_hours is not None:
            hours = self.active_hours
            if (not isinstance(hours, list) or len(hours) != 2
                    or any(type(v) is not int for v in hours)
                    or not 0 <= hours[0] < hours[1] <= 24):
                raise ValueError("active_hours")
        if self.comment_pages_per_note is not None and (type(self.comment_pages_per_note) is not int or self.comment_pages_per_note < 1):
            raise ValueError("comment_pages_per_note")
        if self.session_pacing is not None:
            if self.continuous_daily:
                raise ValueError("session_pacing cannot be combined with continuous_daily")
            validate_session_pacing(self.session_pacing)
        if self.browser_channel not in {"chrome", "chromium", "msedge"}:
            raise ValueError("browser_channel")
        if self.browser_proxy_mode not in ("direct", "system"):
            raise ValueError("browser_proxy_mode")
        for name in ["data_dir", "export_dir"]:
            value = getattr(self, name)
            if not isinstance(value, str) or not value or Path(value).is_absolute() or ".." in Path(value).parts:
                raise ValueError(name)
        if self.total_research_path is not None:
            value = self.total_research_path
            if not isinstance(value, str) or not value or Path(value).is_absolute() or ".." in Path(value).parts:
                raise ValueError("total_research_path")
        if self.state_dir == self.root or self.output_dir == self.root or self.state_dir == self.output_dir:
            raise ValueError("data/export directories must be separate")

    @property
    def state_dir(self):
        return (self.root / self.data_dir).resolve()

    @property
    def browser_profile(self):
        name = {"chrome": "browser-profile", "msedge": "browser-profile-msedge",
                "chromium": "browser-profile-chromium"}[self.browser_channel]
        return self.state_dir / name

    @property
    def output_dir(self):
        return (self.root / self.export_dir).resolve()

    @property
    def total_research_file(self):
        return (self.root / self.total_research_path).resolve() if self.total_research_path else None

    @property
    def daily_notes(self):
        return self.daily_notes_pilot if self.stage == "pilot" else self.daily_notes_formal

    @property
    def daily_requests(self):
        return self.daily_requests_pilot if self.stage == "pilot" else self.daily_requests_formal

    @property
    def collection_limit(self):
        return min(self.target_notes, self.pilot_notes) if self.stage == "pilot" else self.target_notes

    @property
    def sampling_version(self):
        data = json.dumps([self.keywords, self.sort, self.comments_per_note, self.max_comment_pages], ensure_ascii=False)
        if self.monthly_sampling is not None:
            data += json.dumps(self.monthly_sampling, sort_keys=True)
        return hashlib.sha256(data.encode()).hexdigest()[:16]

