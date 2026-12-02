"""Cursor Enterprise quota fetching and parsing from local state.vscdb + DashboardService."""

from __future__ import annotations

import json
import math
import os
import socket
import sqlite3
import sys
import urllib.error
import urllib.request
from datetime import datetime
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


def _format_billing_cycle_reset(
    billing_cycle_end: Any,
    now: datetime | None = None,
) -> str | None:
    if billing_cycle_end is None:
        return None
    if isinstance(billing_cycle_end, bool):
        raise QuotaFetchError(
            "Invalid Cursor usage JSON: billingCycleEnd cannot be bool",
            reason="invalid-payload",
        )
    if isinstance(billing_cycle_end, str):
        cleaned = billing_cycle_end.strip()
        if not cleaned:
            return None
        try:
            ms = float(cleaned)
        except ValueError as exc:
            raise QuotaFetchError(
                f"Invalid Cursor usage JSON: invalid billingCycleEnd {billing_cycle_end!r}",
                reason="invalid-payload",
            ) from exc
    elif isinstance(billing_cycle_end, (int, float)):
        ms = float(billing_cycle_end)
    else:
        raise QuotaFetchError(
            f"Invalid Cursor usage JSON: invalid billingCycleEnd type {type(billing_cycle_end).__name__}",
            reason="invalid-payload",
        )

    if not math.isfinite(ms) or ms <= 0:
        raise QuotaFetchError(
            f"Invalid Cursor usage JSON: billingCycleEnd out of range: {billing_cycle_end!r}",
            reason="invalid-payload",
        )

    ref_now = now if now is not None else datetime.now().astimezone()
    if ref_now.tzinfo is None:
        ref_now = ref_now.astimezone()
    reset_dt = datetime.fromtimestamp(ms / 1000.0, tz=ref_now.tzinfo)
    return f"{reset_dt:%m-%d}重置"


def parse_cursor_period_usage_json(
    raw_data: str | bytes,
    *,
    team_name: str,
    now: datetime | None = None,
) -> QuotaSection:
    """Parse Cursor GetCurrentPeriodUsage JSON response into a QuotaSection."""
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

    remaining_pct = max(0, min(100, round((overall_remaining * 100) / overall_limit)))
    reset_subtitle = _format_billing_cycle_reset(root.get("billingCycleEnd"), now=now)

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
        ),
    )


def _redact_token(text: str, token: str) -> str:
    return text.replace(token, "[REDACTED]") if token else text


def _post_connect_json(
    url: str,
    payload: dict[str, Any],
    *,
    token: str,
    timeout_seconds: int,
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
            f"Cursor API timed out after {timeout_seconds}s",
            reason="timeout",
        ) from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            raise QuotaFetchError(
                f"Cursor API timed out after {timeout_seconds}s",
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
) -> QuotaSection:
    """Fetch personal Cursor Enterprise monthly dollar spend quota."""
    token, backend_url, cached_team_id = load_cursor_credentials(db_path=db_path)
    teams_raw = _post_connect_json(
        f"{backend_url}/aiserver.v1.DashboardService/GetTeams",
        {},
        token=token,
        timeout_seconds=timeout_seconds,
    )
    team_id, team_name = parse_cursor_teams_json(teams_raw, preferred_team_id=cached_team_id)
    usage_raw = _post_connect_json(
        f"{backend_url}/aiserver.v1.DashboardService/GetCurrentPeriodUsage",
        {"teamId": team_id, "includePooledUsage": True},
        token=token,
        timeout_seconds=timeout_seconds,
    )
    return parse_cursor_period_usage_json(usage_raw, team_name=team_name)
