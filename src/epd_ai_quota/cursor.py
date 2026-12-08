"""Cursor Enterprise quota fetching and parsing from local CLI auth / state.vscdb + DashboardService."""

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
_TEAM_SPEND_PAGE_SIZE = 20
_FILTERED_USAGE_PAGE_SIZE = 500
_FILTERED_USAGE_MAX_PAGES = 20


def default_cursor_cli_auth_path() -> Path:
    """Return the Cursor CLI auth.json path (CURSOR_CLI_AUTH_PATH env or ~/.grok/auth.json)."""
    override = os.environ.get("CURSOR_CLI_AUTH_PATH", "").strip()
    if override:
        return Path(os.path.expandvars(os.path.expanduser(override)))
    return Path.home() / ".grok" / "auth.json"


def _default_cursor_plain_auth_path() -> Path:
    """Return the standard plain Cursor CLI auth.json path for the current OS."""
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA", "").strip()
        base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
        return base / "Cursor" / "auth.json"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Cursor" / "auth.json"
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "cursor" / "auth.json"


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


def _first_non_empty_str(mapping: dict[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        val = mapping.get(key)
        if isinstance(val, str):
            cleaned = val.strip()
            if cleaned:
                return cleaned
    return None


def _extract_backend_url(mapping: dict[str, Any]) -> str:
    for key in ("backendUrl", "backend_url"):
        val = mapping.get(key)
        if isinstance(val, str):
            cleaned = val.strip().rstrip("/")
            if cleaned.startswith(("http://", "https://")):
                return cleaned
    return DEFAULT_CURSOR_BACKEND_URL


def _extract_optional_team_id(
    mapping: dict[str, Any],
    keys: tuple[str, ...],
) -> int | None:
    for key in keys:
        raw = mapping.get(key)
        if raw is None:
            continue
        try:
            parsed = _parse_optional_non_bool_int(
                raw,
                key,
                min_value=None,
                allow_numeric_str=True,
            )
        except QuotaFetchError:
            continue
        if parsed is not None:
            return parsed
    return None


def load_cursor_cli_credentials(
    auth_path: Path | None = None,
) -> tuple[str, str, int | None]:
    """Load Cursor access token, backend URL, and optional teamId from Cursor CLI auth.json."""
    resolved = auth_path if auth_path is not None else default_cursor_cli_auth_path()
    if not resolved.is_file():
        raise QuotaFetchError(
            f"Cursor CLI auth file not found: {resolved}",
            reason="missing-auth",
        )

    try:
        raw_text = resolved.read_text(encoding="utf-8")
        root = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, TypeError) as exc:
        raise QuotaFetchError(
            f"Failed to read Cursor CLI auth file {resolved}: {exc}",
            reason="missing-auth",
        ) from exc

    if not isinstance(root, dict):
        raise QuotaFetchError(
            f"Invalid Cursor CLI auth file {resolved}: root is not an object",
            reason="missing-auth",
        )

    session = root.get("cursor::session")
    if isinstance(session, dict):
        token = _first_non_empty_str(session, ("key", "accessToken", "access_token"))
        if token:
            team_id = _extract_optional_team_id(session, ("cursor_team_id", "teamId"))
            backend_url = _extract_backend_url(session)
            return token, backend_url, team_id

    token = _first_non_empty_str(root, ("accessToken", "access_token"))
    if token:
        team_id = _extract_optional_team_id(root, ("teamId", "cursor_team_id"))
        backend_url = _extract_backend_url(root)
        return token, backend_url, team_id

    raise QuotaFetchError(
        f"Cursor CLI access token missing in {resolved}",
        reason="missing-auth",
    )


def load_cursor_state_db_credentials(
    db_path: Path | None = None,
) -> tuple[str, str, int | None]:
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


def _load_cursor_credential_candidates(
    *,
    cli_auth_path: Path | None = None,
    db_path: Path | None = None,
) -> list[tuple[str, str, int | None]]:
    loaders = []
    if cli_auth_path is not None and db_path is not None:
        loaders.append(lambda p=cli_auth_path: load_cursor_cli_credentials(p))
        loaders.append(lambda p=db_path: load_cursor_state_db_credentials(p))
    elif cli_auth_path is not None:
        loaders.append(lambda p=cli_auth_path: load_cursor_cli_credentials(p))
    elif db_path is not None:
        loaders.append(lambda p=db_path: load_cursor_state_db_credentials(p))
    else:
        cli_env = os.environ.get("CURSOR_CLI_AUTH_PATH", "").strip()
        db_env = os.environ.get("CURSOR_STATE_DB", "").strip()
        if cli_env and db_env:
            loaders.append(lambda: load_cursor_cli_credentials(default_cursor_cli_auth_path()))
            loaders.append(lambda: load_cursor_state_db_credentials(default_cursor_state_db_path()))
        elif cli_env:
            loaders.append(lambda: load_cursor_cli_credentials(default_cursor_cli_auth_path()))
        elif db_env:
            loaders.append(lambda: load_cursor_state_db_credentials(default_cursor_state_db_path()))
        else:
            grok_path = default_cursor_cli_auth_path()
            plain_path = _default_cursor_plain_auth_path()
            loaders.append(lambda p=grok_path: load_cursor_cli_credentials(p))
            if os.path.normcase(os.path.abspath(plain_path)) != os.path.normcase(
                os.path.abspath(grok_path)
            ):
                loaders.append(lambda p=plain_path: load_cursor_cli_credentials(p))
            loaders.append(lambda: load_cursor_state_db_credentials(default_cursor_state_db_path()))

    candidates: list[tuple[str, str, int | None]] = []
    seen: set[tuple[str, str]] = set()
    errors: list[QuotaFetchError] = []
    for loader in loaders:
        try:
            token, backend_url, cached_team_id = loader()
        except QuotaFetchError as exc:
            errors.append(exc)
            continue
        key = (token, backend_url)
        if key in seen:
            continue
        seen.add(key)
        candidates.append((token, backend_url, cached_team_id))

    if not candidates:
        if len(loaders) == 1:
            raise errors[0]
        for err in reversed(errors):
            if err.reason == "missing-auth":
                raise err
        raise QuotaFetchError(str(errors[-1]), reason="missing-auth")

    return candidates


def load_cursor_credentials(
    db_path: Path | None = None,
    *,
    cli_auth_path: Path | None = None,
) -> tuple[str, str, int | None]:
    """Load highest-priority Cursor credentials (CLI auth preferred, fallback to state.vscdb)."""
    return _load_cursor_credential_candidates(
        cli_auth_path=cli_auth_path,
        db_path=db_path,
    )[0]


def _parse_json_dict(raw_data: str | bytes, label: str) -> dict[str, Any]:
    try:
        root = json.loads(raw_data)
    except (json.JSONDecodeError, TypeError) as exc:
        raise QuotaFetchError(
            f"Invalid {label}: {exc}",
            reason="invalid-payload",
        ) from exc

    if not isinstance(root, dict):
        raise QuotaFetchError(
            f"Invalid {label}: root is not an object",
            reason="invalid-payload",
        )
    return root


def _parse_optional_non_bool_int(
    value: Any,
    label: str,
    *,
    min_value: int | None = 0,
    allow_numeric_str: bool = False,
) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise QuotaFetchError(f"Invalid {label}: cannot be bool", reason="invalid-payload")
    if isinstance(value, int):
        parsed = value
    elif allow_numeric_str and isinstance(value, str):
        cleaned = value.strip()
        if not cleaned or not (cleaned.isascii() and cleaned.isdigit()):
            raise QuotaFetchError(f"Invalid {label}: {value!r}", reason="invalid-payload")
        parsed = int(cleaned)
    else:
        raise QuotaFetchError(f"Invalid {label}: {value!r}", reason="invalid-payload")

    if min_value is not None and parsed < min_value:
        raise QuotaFetchError(f"Invalid {label}: {value!r}", reason="invalid-payload")
    return parsed


def _parse_finite_number(
    value: Any,
    label: str,
    *,
    min_value: float = 0.0,
    allow_zero: bool = True,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise QuotaFetchError(f"Invalid {label}: {value!r}", reason="invalid-payload")
    num = float(value)
    if not math.isfinite(num) or (num <= 0.0 if not allow_zero else num < min_value):
        raise QuotaFetchError(f"Invalid {label}: {value!r}", reason="invalid-payload")
    return num


def parse_cursor_me_json(raw_data: str | bytes) -> tuple[str, int | None, int | None]:
    """Extract (email, user_id, team_id) from a Cursor GetMe JSON response."""
    root = _parse_json_dict(raw_data, "Cursor GetMe JSON")
    raw_email = root.get("email")
    if not isinstance(raw_email, str) or not raw_email.strip():
        raise QuotaFetchError(
            "Invalid Cursor GetMe JSON: missing non-empty email",
            reason="invalid-payload",
        )
    user_id = _parse_optional_non_bool_int(
        root.get("userId"),
        "Cursor GetMe JSON: userId",
        min_value=0,
        allow_numeric_str=True,
    )
    team_id = _parse_optional_non_bool_int(
        root.get("teamId"),
        "Cursor GetMe JSON: teamId",
        min_value=None,
        allow_numeric_str=False,
    )
    return raw_email.strip(), user_id, team_id


def parse_cursor_teams_json(
    raw_data: str | bytes,
    preferred_team_id: int | None = None,
) -> tuple[int, str]:
    """Select the target Cursor team (id, name) from a GetTeams JSON response."""
    root = _parse_json_dict(raw_data, "Cursor GetTeams JSON")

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
    root = _parse_json_dict(raw_data, "Cursor aggregated usage JSON")
    raw_cost = root.get("totalCostCents")
    if raw_cost is None:
        return 0
    return round(
        _parse_finite_number(
            raw_cost,
            "Cursor aggregated usage JSON: totalCostCents",
            min_value=0.0,
            allow_zero=True,
        )
    )


def build_cursor_quota_section(
    *,
    team_name: str,
    overall_limit_cents: int,
    overall_used_cents: int,
    overall_remaining_cents: int | None = None,
    cycle_start: Any,
    cycle_end: Any,
    today_used_cents: int = 0,
    now: datetime | None = None,
) -> QuotaSection:
    """Build a two-row Cursor QuotaSection with workday-amortized daily budget."""
    if isinstance(today_used_cents, bool) or not isinstance(today_used_cents, int) or today_used_cents < 0:
        raise ValueError(f"today_used_cents must be a non-negative integer, got {today_used_cents!r}")
    if isinstance(overall_limit_cents, bool) or not isinstance(overall_limit_cents, int) or overall_limit_cents < 1:
        raise QuotaFetchError(
            f"Invalid Cursor usage JSON: overall_limit_cents invalid: {overall_limit_cents!r}",
            reason="invalid-payload",
        )
    if isinstance(overall_used_cents, bool) or not isinstance(overall_used_cents, int) or overall_used_cents < 0:
        raise QuotaFetchError(
            f"Invalid Cursor usage JSON: overall_used_cents invalid: {overall_used_cents!r}",
            reason="invalid-payload",
        )

    if overall_remaining_cents is None:
        overall_remaining = max(0, overall_limit_cents - overall_used_cents)
    else:
        overall_remaining = overall_remaining_cents

    ref_now = _resolve_now(now)
    remaining_pct = max(0, min(100, round((overall_remaining * 100) / overall_limit_cents)))
    reset_subtitle = _format_billing_cycle_reset(cycle_end, now=ref_now)

    pool_at_day_start = max(0, min(overall_limit_cents, overall_remaining + today_used_cents))
    remaining_workdays = count_remaining_workdays(cycle_start, cycle_end, ref_now)
    daily_budget_cents = round(pool_at_day_start / remaining_workdays)
    today_remaining_cents = max(0, daily_budget_cents - today_used_cents)
    today_remaining_pct = (
        0
        if daily_budget_cents <= 0
        else max(0, min(100, round((today_remaining_cents * 100) / daily_budget_cents)))
    )

    used_str = format_cents_as_dollars(overall_used_cents)
    limit_str = format_cents_as_dollars(overall_limit_cents)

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
                used_cents=overall_used_cents,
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


def parse_cursor_period_usage_json(
    raw_data: str | bytes,
    *,
    team_name: str,
    today_used_cents: int = 0,
    now: datetime | None = None,
) -> QuotaSection:
    """Parse Cursor GetCurrentPeriodUsage JSON response into a two-row QuotaSection."""
    root = _parse_json_dict(raw_data, "Cursor usage JSON")
    spend = root.get("spendLimitUsage")
    if not isinstance(spend, dict):
        raise QuotaFetchError(
            "Invalid Cursor usage JSON: missing spendLimitUsage",
            reason="invalid-payload",
        )

    overall_limit = _require_non_bool_int(spend, "overallLimit", min_value=1)
    overall_used = _require_non_bool_int(spend, "overallUsed", min_value=0)
    overall_remaining = (
        _require_non_bool_int(spend, "overallRemaining", min_value=0)
        if spend.get("overallRemaining") is not None
        else None
    )

    return build_cursor_quota_section(
        team_name=team_name,
        overall_limit_cents=overall_limit,
        overall_used_cents=overall_used,
        overall_remaining_cents=overall_remaining,
        cycle_start=root.get("billingCycleStart"),
        cycle_end=root.get("billingCycleEnd"),
        today_used_cents=today_used_cents,
        now=now,
    )


def _team_spend_entry_matches(
    entry: dict[str, Any],
    *,
    target_email_norm: str,
    user_id: int | None,
) -> bool:
    if user_id is not None:
        raw_uid = entry.get("userId")
        if not isinstance(raw_uid, bool):
            if isinstance(raw_uid, int) and raw_uid == user_id:
                return True
            if isinstance(raw_uid, str):
                cleaned_uid = raw_uid.strip()
                if cleaned_uid.isascii() and cleaned_uid.isdigit() and int(cleaned_uid) == user_id:
                    return True
    raw_email = entry.get("email")
    return isinstance(raw_email, str) and raw_email.strip().lower() == target_email_norm


def parse_cursor_team_spend_json(
    raw_data: str | bytes,
    *,
    user_email: str,
    user_id: int | None = None,
    team_name: str,
    today_used_cents: int = 0,
    now: datetime | None = None,
) -> QuotaSection:
    """Parse Cursor GetTeamSpend JSON response for the matching team member."""
    root = _parse_json_dict(raw_data, "Cursor GetTeamSpend JSON")
    cycle_start = root.get("subscriptionCycleStart")
    cycle_end = root.get("nextCycleStart")
    if cycle_start is None or cycle_end is None:
        raise QuotaFetchError(
            "Invalid Cursor GetTeamSpend JSON: missing subscriptionCycleStart or nextCycleStart",
            reason="invalid-payload",
        )

    members_raw = root.get("teamMemberSpend")
    if not isinstance(members_raw, list):
        raise QuotaFetchError(
            "Invalid Cursor GetTeamSpend JSON: missing teamMemberSpend list",
            reason="invalid-payload",
        )

    target_email_norm = user_email.strip().lower()
    matched: dict[str, Any] | None = None
    for entry in members_raw:
        if not isinstance(entry, dict):
            raise QuotaFetchError(
                "Invalid Cursor GetTeamSpend JSON: member entry is not an object",
                reason="invalid-payload",
            )
        if matched is None and _team_spend_entry_matches(
            entry,
            target_email_norm=target_email_norm,
            user_id=user_id,
        ):
            matched = entry

    if matched is None:
        raise QuotaFetchError(
            f"Invalid Cursor GetTeamSpend JSON: no matching member for {user_email}",
            reason="invalid-payload",
        )

    raw_limit = matched.get("effectivePerUserLimitDollars")
    if raw_limit is None:
        raw_limit = matched.get("monthlyLimitDollars")
    limit_dollars = _parse_finite_number(
        raw_limit,
        "Cursor GetTeamSpend JSON: limit dollars",
        allow_zero=False,
    )
    overall_limit_cents = round(limit_dollars * 100)

    raw_used = matched.get("overallSpendCents")
    if raw_used is None:
        raw_used = matched.get("spendCents")
    if raw_used is None:
        overall_used_cents = 0
    else:
        overall_used_cents = round(
            _parse_finite_number(
                raw_used,
                "Cursor GetTeamSpend JSON: spend cents",
                min_value=0.0,
                allow_zero=True,
            )
        )

    return build_cursor_quota_section(
        team_name=team_name,
        overall_limit_cents=overall_limit_cents,
        overall_used_cents=overall_used_cents,
        overall_remaining_cents=None,
        cycle_start=cycle_start,
        cycle_end=cycle_end,
        today_used_cents=today_used_cents,
        now=now,
    )


def parse_cursor_filtered_usage_page_json(
    raw_data: str | bytes,
    *,
    user_id: int | None = None,
) -> tuple[float, int, int]:
    """Parse one GetFilteredUsageEvents page into (charged_cents_sum, page_event_count, total_count)."""
    root = _parse_json_dict(raw_data, "Cursor GetFilteredUsageEvents JSON")
    total_count = _parse_optional_non_bool_int(
        root.get("totalUsageEventsCount"),
        "Cursor GetFilteredUsageEvents JSON: totalUsageEventsCount",
        min_value=0,
        allow_numeric_str=False,
    )
    if total_count is None:
        total_count = 0

    raw_events = root.get("usageEventsDisplay")
    if raw_events is None:
        events: list[Any] = []
    elif isinstance(raw_events, list):
        events = raw_events
    else:
        raise QuotaFetchError(
            "Invalid Cursor GetFilteredUsageEvents JSON: usageEventsDisplay is not a list",
            reason="invalid-payload",
        )

    page_cents = 0.0
    for ev in events:
        if not isinstance(ev, dict):
            raise QuotaFetchError(
                "Invalid Cursor GetFilteredUsageEvents JSON: event entry is not an object",
                reason="invalid-payload",
            )
        owning_user = ev.get("owningUser")
        if user_id is not None and owning_user is not None and str(owning_user) != str(user_id):
            continue
        raw_charged = ev.get("chargedCents")
        if raw_charged is None:
            continue
        page_cents += _parse_finite_number(
            raw_charged,
            "Cursor GetFilteredUsageEvents JSON: chargedCents",
            min_value=0.0,
            allow_zero=True,
        )

    return page_cents, len(events), total_count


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


def _fetch_cursor_with_credentials(
    *,
    token: str,
    backend_url: str,
    cached_team_id: int | None,
    deadline: float,
    timeout_seconds: int,
    now: datetime | None,
) -> QuotaSection:
    me_raw = _post_connect_json(
        f"{backend_url}/aiserver.v1.DashboardService/GetMe",
        {},
        token=token,
        timeout_seconds=_remaining_timeout(deadline, timeout_seconds),
    )
    user_email, user_id, me_team_id = parse_cursor_me_json(me_raw)

    teams_raw = _post_connect_json(
        f"{backend_url}/aiserver.v1.DashboardService/GetTeams",
        {},
        token=token,
        timeout_seconds=_remaining_timeout(deadline, timeout_seconds),
    )
    preferred_team_id = cached_team_id if cached_team_id is not None else me_team_id
    team_id, team_name = parse_cursor_teams_json(teams_raw, preferred_team_id=preferred_team_id)

    team_spend_raw = _post_connect_json(
        f"{backend_url}/aiserver.v1.DashboardService/GetTeamSpend",
        {
            "teamId": team_id,
            "searchTerm": user_email,
            "page": 1,
            "pageSize": _TEAM_SPEND_PAGE_SIZE,
        },
        token=token,
        timeout_seconds=_remaining_timeout(deadline, timeout_seconds),
    )

    ref_now = _resolve_now(now)
    start_ms, end_ms = local_day_window_ms(ref_now)
    today_charged_float = 0.0
    fetched = 0
    for page in range(1, _FILTERED_USAGE_MAX_PAGES + 1):
        payload: dict[str, Any] = {
            "teamId": team_id,
            "startDate": start_ms,
            "endDate": end_ms,
            "page": page,
            "pageSize": _FILTERED_USAGE_PAGE_SIZE,
        }
        if user_id is not None:
            payload["userId"] = user_id
        page_raw = _post_connect_json(
            f"{backend_url}/aiserver.v1.DashboardService/GetFilteredUsageEvents",
            payload,
            token=token,
            timeout_seconds=_remaining_timeout(deadline, timeout_seconds),
        )
        page_cents, page_count, total_count = parse_cursor_filtered_usage_page_json(
            page_raw,
            user_id=user_id,
        )
        today_charged_float += page_cents
        fetched += page_count
        if (
            page_count == 0
            or (total_count > 0 and fetched >= total_count)
            or (total_count == 0 and page_count < _FILTERED_USAGE_PAGE_SIZE)
        ):
            break

    return parse_cursor_team_spend_json(
        team_spend_raw,
        user_email=user_email,
        user_id=user_id,
        team_name=team_name,
        today_used_cents=round(today_charged_float),
        now=ref_now,
    )


def fetch_cursor(
    timeout_seconds: int = DEFAULT_CURSOR_TIMEOUT_SECONDS,
    db_path: Path | None = None,
    now: datetime | None = None,
    *,
    cli_auth_path: Path | None = None,
) -> QuotaSection:
    """Fetch personal Cursor Enterprise monthly and dynamic daily dollar spend quota."""
    candidates = _load_cursor_credential_candidates(
        cli_auth_path=cli_auth_path,
        db_path=db_path,
    )
    deadline = time.monotonic() + float(timeout_seconds)

    for index, (token, backend_url, cached_team_id) in enumerate(candidates):
        try:
            return _fetch_cursor_with_credentials(
                token=token,
                backend_url=backend_url,
                cached_team_id=cached_team_id,
                deadline=deadline,
                timeout_seconds=timeout_seconds,
                now=now,
            )
        except QuotaFetchError as exc:
            if exc.reason == "missing-auth" and index + 1 < len(candidates):
                continue
            raise

    raise QuotaFetchError("Cursor credentials unavailable", reason="missing-auth")
