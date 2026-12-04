"""Local daily baseline tracking and active-hours-amortized quota rows for Gemini Models."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime, time, timedelta, tzinfo
from pathlib import Path
from typing import Any

from .models import QuotaRow
from .state import write_json_atomic

ACTIVE_START_TIME = time(9, 30)
ACTIVE_END_TIME = time(23, 0)
_RESET_UNUSED_THRESHOLD_SECONDS = 86400
_CYCLE_RESET_FRACTION_JUMP = 0.02
_CYCLE_RESET_TS_JUMP_SECONDS = 3600


def _resolve_now(now: datetime | None = None) -> datetime:
    ref = now if now is not None else datetime.now().astimezone()
    return ref.astimezone() if ref.tzinfo is None else ref


def _require_finite_float(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number, got {value!r}")
    num = float(value)
    if not math.isfinite(num):
        raise ValueError(f"{label} must be a finite number, got {value!r}")
    return num


def _require_fraction(value: Any, label: str) -> float:
    num = _require_finite_float(value, label)
    if num < 0.0 or num > 1.0:
        raise ValueError(f"{label} must be in [0.0, 1.0], got {value!r}")
    return num


@dataclass(frozen=True)
class GeminiDailyBaseline:
    """Persisted daily starting snapshot for Gemini weekly quota amortization."""

    date_key: str
    reset_ts: float | None
    day_start_fraction: float
    last_fraction: float
    updated_at: float
    day_start_at: float

    def __post_init__(self) -> None:
        if not isinstance(self.date_key, str) or not self.date_key.strip():
            raise ValueError(f"date_key must be a non-empty string, got {self.date_key!r}")
        if self.reset_ts is not None:
            object.__setattr__(self, "reset_ts", _require_finite_float(self.reset_ts, "reset_ts"))
        object.__setattr__(
            self,
            "day_start_fraction",
            _require_fraction(self.day_start_fraction, "day_start_fraction"),
        )
        object.__setattr__(
            self,
            "last_fraction",
            _require_fraction(self.last_fraction, "last_fraction"),
        )
        object.__setattr__(
            self,
            "updated_at",
            _require_finite_float(self.updated_at, "updated_at"),
        )
        object.__setattr__(
            self,
            "day_start_at",
            _require_finite_float(self.day_start_at, "day_start_at"),
        )


def default_gemini_baseline_path() -> Path:
    """Return the portable Gemini daily baseline path (~/.cache/epd-ai-quota/gemini-daily.json)."""
    return Path.home() / ".cache" / "epd-ai-quota" / "gemini-daily.json"


def load_gemini_baseline(path: Path) -> GeminiDailyBaseline | None:
    """Load and validate Gemini daily baseline; return None if missing or malformed."""
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None

    if not isinstance(data, dict):
        return None

    raw_day_start_at = data["day_start_at"] if "day_start_at" in data else data.get("updated_at")
    try:
        return GeminiDailyBaseline(
            date_key=data.get("date_key"),  # type: ignore[arg-type]
            reset_ts=data.get("reset_ts"),  # type: ignore[arg-type]
            day_start_fraction=data.get("day_start_fraction"),  # type: ignore[arg-type]
            last_fraction=data.get("last_fraction"),  # type: ignore[arg-type]
            updated_at=data.get("updated_at"),  # type: ignore[arg-type]
            day_start_at=raw_day_start_at,  # type: ignore[arg-type]
        )
    except (TypeError, ValueError):
        return None


def save_gemini_baseline(path: Path, baseline: GeminiDailyBaseline) -> None:
    """Atomically write the Gemini daily baseline JSON file."""
    write_json_atomic(
        path,
        {
            "date_key": baseline.date_key,
            "reset_ts": baseline.reset_ts,
            "day_start_fraction": baseline.day_start_fraction,
            "last_fraction": baseline.last_fraction,
            "updated_at": baseline.updated_at,
            "day_start_at": baseline.day_start_at,
        },
    )


def _active_window_overlap_seconds(start_dt: datetime, end_dt: datetime) -> float:
    """Return total overlap seconds with Mon-Sun 09:30-23:00 local active hours."""
    if end_dt <= start_dt:
        return 0.0
    tz = start_dt.tzinfo
    end_local = end_dt.astimezone(tz) if tz is not None and end_dt.tzinfo != tz else end_dt
    total = 0.0
    day = start_dt.date()
    last_day = end_local.date()
    while day <= last_day:
        active_start = datetime.combine(day, ACTIVE_START_TIME, tzinfo=tz)
        active_end = datetime.combine(day, ACTIVE_END_TIME, tzinfo=tz)
        lo = max(active_start, start_dt)
        hi = min(active_end, end_local)
        if hi > lo:
            total += (hi - lo).total_seconds()
        day += timedelta(days=1)
    return total


def compute_gemini_daily_share(
    *,
    reset_ts: float | None,
    day_start_at: float,
    tz: tzinfo | None = None,
) -> float:
    """Compute today's share of remaining Mon-Sun 09:30-23:00 active hours until reset."""
    resolved_tz = tz if tz is not None else datetime.now().astimezone().tzinfo
    start_dt = datetime.fromtimestamp(
        _require_finite_float(day_start_at, "day_start_at"),
        tz=resolved_tz,
    )
    if reset_ts is None or reset_ts < _RESET_UNUSED_THRESHOLD_SECONDS:
        end_dt = start_dt + timedelta(days=7)
    else:
        valid_reset_ts = _require_finite_float(reset_ts, "reset_ts")
        end_dt = datetime.fromtimestamp(valid_reset_ts, tz=resolved_tz)
        if end_dt <= start_dt:
            return 1.0

    total_active_secs = _active_window_overlap_seconds(start_dt, end_dt)
    if total_active_secs <= 0.0:
        return 1.0

    next_midnight = datetime.combine(
        start_dt.date() + timedelta(days=1),
        time(0, 0),
        tzinfo=resolved_tz,
    )
    today_end_dt = min(end_dt, next_midnight)
    today_active_secs = _active_window_overlap_seconds(start_dt, today_end_dt)
    return max(0.0, min(1.0, today_active_secs / total_active_secs))


def reconcile_gemini_baseline(
    prev: GeminiDailyBaseline | None,
    *,
    current_fraction: float,
    current_reset_ts: float | None,
    now: datetime,
) -> GeminiDailyBaseline:
    """Reconcile a new Gemini weekly sample against any prior same-day baseline."""
    ref_now = _resolve_now(now)
    now_ts = ref_now.timestamp()
    today_key = ref_now.date().isoformat()
    frac = max(0.0, min(1.0, _require_finite_float(current_fraction, "current_fraction")))
    reset_ts = (
        None
        if current_reset_ts is None
        else _require_finite_float(current_reset_ts, "current_reset_ts")
    )

    if prev is None or prev.date_key != today_key:
        day_start_fraction = frac
        day_start_at = now_ts
    else:
        cycle_reset = (frac - prev.last_fraction > _CYCLE_RESET_FRACTION_JUMP) or (
            prev.reset_ts is not None
            and prev.reset_ts >= _RESET_UNUSED_THRESHOLD_SECONDS
            and (
                reset_ts is None
                or reset_ts < _RESET_UNUSED_THRESHOLD_SECONDS
                or reset_ts - prev.reset_ts > _CYCLE_RESET_TS_JUMP_SECONDS
            )
        )
        day_start_fraction = 1.0 if cycle_reset else max(prev.day_start_fraction, frac)
        day_start_at = now_ts if cycle_reset else prev.day_start_at

    return GeminiDailyBaseline(
        date_key=today_key,
        reset_ts=reset_ts,
        day_start_fraction=day_start_fraction,
        last_fraction=frac,
        updated_at=now_ts,
        day_start_at=day_start_at,
    )


def format_quota_pct(pct: float) -> str:
    """Format a quota percentage without trailing .0 for whole percents."""
    clamped = max(0.0, _require_finite_float(pct, "pct"))
    tenths = round(clamped * 10)
    if tenths % 10 == 0:
        return f"{tenths // 10}%"
    return f"{tenths / 10:.1f}%"


def build_gemini_daily_row(
    *,
    current_fraction: float,
    day_start_fraction: float,
    reset_ts: float | None,
    day_start_at: float | None = None,
    now: datetime | None = None,
) -> QuotaRow:
    """Build the active-hours-amortized '今日' QuotaRow for Gemini Models."""
    ref_now = _resolve_now(now)
    effective_start_at = (
        ref_now.timestamp()
        if day_start_at is None
        else _require_finite_float(day_start_at, "day_start_at")
    )
    share = compute_gemini_daily_share(
        reset_ts=reset_ts,
        day_start_at=effective_start_at,
        tz=ref_now.tzinfo,
    )
    daily_budget_pct = (day_start_fraction * 100.0) * share
    today_used_pct = max(0.0, (day_start_fraction - current_fraction) * 100.0)
    today_remaining_pct = (
        0
        if daily_budget_pct <= 0
        else max(0, min(100, round(((daily_budget_pct - today_used_pct) * 100.0) / daily_budget_pct)))
    )
    return QuotaRow(
        label="今日",
        remaining_percent=today_remaining_pct,
        reset_text=f"已用{format_quota_pct(today_used_pct)} / {format_quota_pct(daily_budget_pct)}",
        min_delta_pct_floor=10,
    )
