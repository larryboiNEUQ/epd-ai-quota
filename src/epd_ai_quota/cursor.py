"""Cursor Enterprise quota fetching and parsing from local state.vscdb + DashboardService."""

from __future__ import annotations

import json
import math
import os
import socket
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .models import BadgeStyle, QuotaFetchError, QuotaRow, QuotaSection

DEFAULT_CURSOR_BACKEND_URL = "https://api2.cursor.sh"
DEFAULT_CURSOR_TIMEOUT_SECONDS = 30
_SQLITE_RO_TIMEOUT_SECONDS = 5.0
_TOKEN_KEY = "cursorAuth/accessToken"
_BACKEND_URL_KEY = "cursorAuth/storedServerBackendUrl"
_CACHED_TEAM_KEY = "cursorAuth/cachedTeam"


def default_cursor_state_db_path() -> Path:
    """Return the Cursor state.vscdb path (CURSOR_STATE_DB env or OS standard path)."""
    override = os.environ.get("CURSOR_STATE_DB", "").strip()
    if override:
        return Path(os.path.expandvars(os.path.expanduser(override)))

    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA", "").strip()
        base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
        base = Path(xdg) if xdg else Path.home() / ".config"

    return base / "Cursor" / "User" / "globalStorage" / "state.vscdb"


def _decode_db_text(raw: Any) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace").strip() or None
    if isinstance(raw, str):
        return raw.strip() or None
    return str(raw).strip() or None


def load_cursor_credentials(db_path: Path | None = None) -> tuple[str, str, int | None]:
    """Load Cursor access token, backend URL, and optional cached teamId from state.vscdb."""
    resolved = db_path if db_path is not None else default_cursor_state_db_path()
    if not resolved.is_file():
        raise QuotaFetchError(
            f"Cursor state DB not found: {resolved}",
            reason="missing-auth",
        )

    uri = f"{resolved.resolve().as_uri()}?mode=ro"
    values: dict[str, str | None] = {}
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=_SQLITE_RO_TIMEOUT_SECONDS)
        rows = conn.execute(
            "SELECT key, value FROM ItemTable WHERE key IN (?, ?, ?)",
            (_TOKEN_KEY, _BACKEND_URL_KEY, _CACHED_TEAM_KEY),
        ).fetchall()
        for key, value in rows:
            values[str(key)] = _decode_db_text(value)
    except (sqlite3.Error, OSError) as exc:
        raise QuotaFetchError(
            f"Failed to read Cursor state DB {resolved}: {exc}",
            reason="launch-error",
        ) from exc
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    token = values.get(_TOKEN_KEY)
    if not token:
        raise QuotaFetchError(
            "Cursor access token missing in state DB",
            reason="missing-auth",
        )

    raw_backend = values.get(_BACKEND_URL_KEY) or DEFAULT_CURSOR_BACKEND_URL
    backend_url = raw_backend.rstrip("/")
    if not backend_url.startswith(("http://", "https://")):
        backend_url = DEFAULT_CURSOR_BACKEND_URL

    cached_team_id: int | None = None
    raw_team = values.get(_CACHED_TEAM_KEY)
    if raw_team:
        try:
            team_obj = json.loads(raw_team)
            if isinstance(team_obj, dict):
                tid = team_obj.get("teamId")
                if isinstance(tid, int) and not isinstance(tid, bool):
                    cached_team_id = tid
        except (json.JSONDecodeError, TypeError):
            cached_team_id = None

    return token, backend_url, cached_team_id


def parse_cursor_teams_json(
    raw_data: str | bytes,
    preferred_team_id: int | None = None,
) -> tuple[int, str]:
    """Select the target Cursor team (id, name) from a GetTeams JSON response."""
    try:
        root = json.loads(raw_data)
    except (json.JSONDecodeError, TypeError) as exc:
        raise QuotaFetchError(
            f"Invalid Cursor GetTeams JSON: {exc}",
            reason="invalid-payload",
        ) from exc

    if not isinstance(root, dict):
        raise QuotaFetchError(
            "Invalid Cursor GetTeams JSON: root is not an object",
            reason="invalid-payload",
        )

    teams_raw = root.get("teams")
    if not isinstance(teams_raw, list) or not teams_raw:
        raise QuotaFetchError(
            "Invalid Cursor GetTeams JSON: missing non-empty teams list",
            reason="invalid-payload",
        )

    parsed_teams: list[tuple[int, str, dict[str, Any]]] = []
    for entry in teams_raw:
        if not isinstance(entry, dict):
            raise QuotaFetchError(
                "Invalid Cursor GetTeams JSON: team entry is not an object",
                reason="invalid-payload",
            )
        tid = entry.get("id")
        name = entry.get("name")
        if (
            isinstance(tid, bool)
            or not isinstance(tid, int)
            or not isinstance(name, str)
            or not name.strip()
        ):
            raise QuotaFetchError(
                "Invalid Cursor GetTeams JSON: team entry missing valid id or name",
                reason="invalid-payload",
            )
        parsed_teams.append((tid, name.strip(), entry))

    if preferred_team_id is not None:
        for tid, name, _ in parsed_teams:
            if tid == preferred_team_id:
                return tid, name

    for tid, name, entry in parsed_teams:
        is_ent_or_billing = bool(entry.get("isEnterprise")) or bool(entry.get("hasBilling"))
        if is_ent_or_billing and not bool(entry.get("isPersonalPlanTeam")):
            return tid, name

    for tid, name, entry in parsed_teams:
        if bool(entry.get("isEnterprise")) or bool(entry.get("hasBilling")):
            return tid, name

    tid, name, _ = parsed_teams[0]
    return tid, name


def format_cents_as_dollars(cents: int) -> str:
    """Format cents cleanly as USD (e.g. 160000 -> '$1,600', 22692 -> '$226.9')."""
    clamped = max(0, int(cents))
    if clamped >= 100_000:
        return f"${round(clamped / 100):,}"
    tenths = round(clamped / 10)
    if tenths % 10 == 0:
        return f"${tenths // 10:,}"
    return f"${tenths / 10:,.1f}"


def _require_non_bool_int(
    obj: dict[str, Any],
    key: str,
    *,
    min_value: int,
) -> int:
    raw = obj.get(key)
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < min_value:
        raise QuotaFetchError(
            f"Invalid Cursor usage JSON: spendLimitUsage.{key} invalid: {raw!r}",
            reason="invalid-payload",
        )
    return raw


def _resolve_now(now: datetime | None = None) -> datetime:
    ref_now = now if now is not None else datetime.now().astimezone()
    return ref_now if ref_now.tzinfo is not None else ref_now.astimezone()


def _parse_epoch_ms(
    value: Any,
    field_name: str,
    *,
    required: bool = True,
) -> float | None:
    if value is None:
        if required:
            raise QuotaFetchError(
                f"Invalid Cursor usage JSON: missing {field_name}",
                reason="invalid-payload",
            )
        return None
    if isinstance(value, bool):
        raise QuotaFetchError(
            f"Invalid Cursor usage JSON: {field_name} cannot be bool",
            reason="invalid-payload",
        )
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            if required:
                raise QuotaFetchError(
                    f"Invalid Cursor usage JSON: empty {field_name}",
                    reason="invalid-payload",
                )
            return None
        try:
            ms = float(cleaned)
        except ValueError as exc:
            raise QuotaFetchError(
                f"Invalid Cursor usage JSON: invalid {field_name} {value!r}",
                reason="invalid-payload",
            ) from exc
    elif isinstance(value, (int, float)):
        ms = float(value)
    else:
        raise QuotaFetchError(
            f"Invalid Cursor usage JSON: invalid {field_name} type {type(value).__name__}",
            reason="invalid-payload",
        )

    if not math.isfinite(ms) or ms <= 0:
        raise QuotaFetchError(
            f"Invalid Cursor usage JSON: {field_name} out of range: {value!r}",
            reason="invalid-payload",
        )
    return ms


def _format_billing_cycle_reset(
    billing_cycle_end: Any,
    now: datetime | None = None,
) -> str | None:
    ms = _parse_epoch_ms(billing_cycle_end, "billingCycleEnd", required=False)
    if ms is None:
        return None
    ref_now = _resolve_now(now)
    reset_dt = datetime.fromtimestamp(ms / 1000.0, tz=ref_now.tzinfo)
    return f"{reset_dt:%m-%d}重置"


def count_remaining_workdays(
    billing_cycle_start: Any,
    billing_cycle_end: Any,
    now: datetime,
) -> int:
    """Count remaining Mon-Fri workdays from now.date() through billingCycleEnd, floored at 1."""
    start_ms = _parse_epoch_ms(billing_cycle_start, "billingCycleStart", required=True)
    end_ms = _parse_epoch_ms(billing_cycle_end, "billingCycleEnd", required=True)
    assert start_ms is not None and end_ms is not None
    if end_ms <= start_ms:
        raise QuotaFetchError(
            "Invalid Cursor usage JSON: billingCycleEnd must be after billingCycleStart",
            reason="invalid-payload",
        )

    ref_now = _resolve_now(now)
    start_dt = datetime.fromtimestamp(start_ms / 1000.0, tz=ref_now.tzinfo)
    end_dt = datetime.fromtimestamp(end_ms / 1000.0, tz=ref_now.tzinfo)
    cycle_days = max(1, round((end_dt - start_dt).total_seconds() / 86400))

    today = ref_now.date()
    start_date = start_dt.date()
    count = sum(
        1
        for i in range(cycle_days)
        if (day := start_date + timedelta(days=i)) >= today and day.weekday() < 5
    )
    return max(1, count)


def local_day_window_ms(now: datetime) -> tuple[int, int]:
    """Return [local midnight, next local midnight) in epoch milliseconds."""
    ref_now = _resolve_now(now)
    day_start = ref_now.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = day_start + timedelta(days=1)
    return int(day_start.timestamp() * 1000), int(day_end.timestamp() * 1000)


def parse_cursor_today_spend_cents(raw_data: str | bytes) -> int:
    """Parse GetAggregatedUsageEvents JSON response into integer spend cents."""
    try:
        root = json.loads(raw_data)
    except (json.JSONDecodeError, TypeError) as exc:
        raise QuotaFetchError(
            f"Invalid Cursor aggregated usage JSON: {exc}",
            reason="invalid-payload",
        ) from exc

    if not isinstance(root, dict):
        raise QuotaFetchError(
            "Invalid Cursor aggregated usage JSON: root is not an object",
            reason="invalid-payload",
        )

    raw_cost = root.get("totalCostCents")
    if raw_cost is None:
        return 0
    if (
        isinstance(raw_cost, bool)
        or not isinstance(raw_cost, (int, float))
        or not math.isfinite(float(raw_cost))
        or float(raw_cost) < 0
    ):
        raise QuotaFetchError(
            f"Invalid Cursor aggregated usage JSON: totalCostCents invalid: {raw_cost!r}",
            reason="invalid-payload",
        )
    return round(float(raw_cost))


def parse_cursor_period_usage_json(
    raw_data: str | bytes,
    *,
    team_name: str,
    today_used_cents: int = 0,
    now: datetime | None = None,
) -> QuotaSection:
    """Parse Cursor GetCurrentPeriodUsage JSON response into a two-row QuotaSection."""
    if isinstance(today_used_cents, bool) or not isinstance(today_used_cents, int) or today_used_cents < 0:
        raise ValueError(f"today_used_cents must be a non-negative integer, got {today_used_cents!r}")

    try:
        root = json.loads(raw_data)
    except (json.JSONDecodeError, TypeError) as exc:
        raise QuotaFetchError(
            f"Invalid Cursor usage JSON: {exc}",
            reason="invalid-payload",
        ) from exc

    if not isinstance(root, dict):
        raise QuotaFetchError(
            "Invalid Cursor usage JSON: root is not an object",
            reason="invalid-payload",
        )

    spend = root.get("spendLimitUsage")
    if not isinstance(spend, dict):
        raise QuotaFetchError(
            "Invalid Cursor usage JSON: missing spendLimitUsage",
            reason="invalid-payload",
        )

    overall_limit = _require_non_bool_int(spend, "overallLimit", min_value=1)
    overall_used = _require_non_bool_int(spend, "overallUsed", min_value=0)
    if spend.get("overallRemaining") is not None:
        overall_remaining = _require_non_bool_int(spend, "overallRemaining", min_value=0)
    else:
        overall_remaining = max(0, overall_limit - overall_used)

    ref_now = _resolve_now(now)
    remaining_pct = max(0, min(100, round((overall_remaining * 100) / overall_limit)))
    reset_subtitle = _format_billing_cycle_reset(root.get("billingCycleEnd"), now=ref_now)

    pool_at_day_start = max(0, min(overall_limit, overall_remaining + today_used_cents))
    remaining_workdays = count_remaining_workdays(
        root.get("billingCycleStart"),
        root.get("billingCycleEnd"),
        ref_now,
    )
    daily_budget_cents = round(pool_at_day_start / remaining_workdays)
    today_remaining_cents = max(0, daily_budget_cents - today_used_cents)
    today_remaining_pct = (
        0
        if daily_budget_cents <= 0
        else max(0, min(100, round((today_remaining_cents * 100) / daily_budget_cents)))
    )

    used_str = format_cents_as_dollars(overall_used)
    limit_str = format_cents_as_dollars(overall_limit)

    return QuotaSection(
        title=f"Cursor ({team_name})",
        badge="CUR",
        badge_style=BadgeStyle.BLACK,
        subtitle=reset_subtitle,
        rows=(
            QuotaRow(
                label="月额度",
                remaining_percent=remaining_pct,
                reset_text=f"已用{used_str} / {limit_str}",
                used_cents=overall_used,
            ),
            QuotaRow(
                label="今日",
                remaining_percent=today_remaining_pct,
                reset_text=(
                    f"已用{format_cents_as_dollars(today_used_cents)}"
                    f" / {format_cents_as_dollars(daily_budget_cents)}"
                ),
                used_cents=today_used_cents,
                min_delta_pct_floor=10,
            ),
        ),
    )


def _redact_token(text: str, token: str) -> str:
    return text.replace(token, "[REDACTED]") if token else text


def _remaining_timeout(deadline: float, total_timeout: int) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise QuotaFetchError(
            f"Cursor API timed out after {total_timeout}s",
            reason="timeout",
        )
    return remaining


def _post_connect_json(
    url: str,
    payload: dict[str, Any],
    *,
    token: str,
    timeout_seconds: float,
) -> bytes:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "Authorization": f"Bearer {token}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = _redact_token(exc.read(512).decode("utf-8", errors="replace").strip(), token)
        except Exception:
            detail = ""
        reason = "missing-auth" if exc.code in (401, 403) else "provider-error"
        msg = f"Cursor API HTTP {exc.code}: {detail}" if detail else f"Cursor API HTTP {exc.code}"
        raise QuotaFetchError(msg, reason=reason) from exc
    except (TimeoutError, socket.timeout) as exc:
        raise QuotaFetchError(
            f"Cursor API timed out after {timeout_seconds:g}s",
            reason="timeout",
        ) from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            raise QuotaFetchError(
                f"Cursor API timed out after {timeout_seconds:g}s",
                reason="timeout",
            ) from exc
        detail = _redact_token(str(exc.reason or exc), token)
        raise QuotaFetchError(
            f"Cursor API connection failed: {detail}",
            reason="provider-error",
        ) from exc
    except OSError as exc:
        detail = _redact_token(str(exc), token)
        raise QuotaFetchError(
            f"Cursor API request failed: {detail}",
            reason="provider-error",
        ) from exc


def fetch_cursor(
    timeout_seconds: int = DEFAULT_CURSOR_TIMEOUT_SECONDS,
    db_path: Path | None = None,
    now: datetime | None = None,
) -> QuotaSection:
    """Fetch personal Cursor Enterprise monthly and dynamic daily dollar spend quota."""
    token, backend_url, cached_team_id = load_cursor_credentials(db_path=db_path)
    deadline = time.monotonic() + float(timeout_seconds)

    teams_raw = _post_connect_json(
        f"{backend_url}/aiserver.v1.DashboardService/GetTeams",
        {},
        token=token,
        timeout_seconds=_remaining_timeout(deadline, timeout_seconds),
    )
    team_id, team_name = parse_cursor_teams_json(teams_raw, preferred_team_id=cached_team_id)

    usage_raw = _post_connect_json(
        f"{backend_url}/aiserver.v1.DashboardService/GetCurrentPeriodUsage",
        {"teamId": team_id, "includePooledUsage": True},
        token=token,
        timeout_seconds=_remaining_timeout(deadline, timeout_seconds),
    )

    ref_now = _resolve_now(now)
    start_ms, end_ms = local_day_window_ms(ref_now)
    today_events_raw = _post_connect_json(
        f"{backend_url}/aiserver.v1.DashboardService/GetAggregatedUsageEvents",
        {"teamId": team_id, "startDate": start_ms, "endDate": end_ms},
        token=token,
        timeout_seconds=_remaining_timeout(deadline, timeout_seconds),
    )
    today_used_cents = parse_cursor_today_spend_cents(today_events_raw)

    return parse_cursor_period_usage_json(
        usage_raw,
        team_name=team_name,
        today_used_cents=today_used_cents,
        now=ref_now,
    )
