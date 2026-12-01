"""Cross-platform quota fetching and parsing for Antigravity (agy) and Codex."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .models import BadgeStyle, QuotaRow, QuotaSection


class QuotaFetchError(RuntimeError):
    """Raised when a quota CLI binary is missing, fails, or returns invalid data."""


def _is_windows() -> bool:
    return sys.platform == "win32"


def _subprocess_creation_flags() -> int:
    if _is_windows():
        return getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return 0


def _wrap_command(binary_path: str, args: list[str]) -> list[str]:
    if _is_windows() and binary_path.lower().endswith((".cmd", ".bat")):
        return ["cmd.exe", "/c", binary_path, *args]
    return [binary_path, *args]


def _check_executable(candidate: Path) -> str | None:
    if not candidate.is_file():
        return None
    if _is_windows():
        return str(candidate)
    return str(candidate) if os.access(candidate, os.X_OK) else None


def _windows_common_dirs() -> list[Path]:
    dirs: list[Path] = []
    local_app_data = os.environ.get("LOCALAPPDATA")
    user_profile = os.environ.get("USERPROFILE")
    app_data = os.environ.get("APPDATA")

    if user_profile:
        dirs.append(Path(user_profile) / ".local" / "bin")
    if app_data:
        dirs.append(Path(app_data) / "npm")
    if local_app_data:
        lad = Path(local_app_data)
        dirs.extend([
            lad,
            lad / "Microsoft" / "WinGet" / "Links",
            lad / "Programs",
            lad / "Programs" / "Antigravity",
        ])
    return dirs


def _posix_common_dirs() -> list[Path]:
    home = Path.home()
    return [
        home / ".local" / "bin",
        Path("/opt/homebrew/bin"),
        Path("/usr/local/bin"),
        Path("/usr/bin"),
    ]


def _search_dir_for_binary(directory: Path, name: str) -> str | None:
    if not directory.is_dir():
        return None
    if _is_windows():
        pathext = os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD")
        exts = [ext.lower() for ext in pathext.split(";") if ext]
        candidates = [directory / name, *(directory / f"{name}{ext}" for ext in exts)]
    else:
        candidates = [directory / name]
    for cand in candidates:
        found = _check_executable(cand)
        if found:
            return found
    return None


def resolve_binary(
    name: str,
    cli_flag: str | None = None,
    env_key: str | None = None,
) -> str | None:
    """Resolve an executable via CLI flag -> env var -> PATH -> OS common locations."""

    def resolve_explicit(raw: str) -> str | None:
        cleaned = raw.strip()
        if not cleaned:
            return None
        expanded = os.path.expandvars(os.path.expanduser(cleaned))
        path = Path(expanded)
        if path.is_absolute() or os.sep in expanded or "/" in expanded:
            return _check_executable(path)
        return shutil.which(expanded)

    if cli_flag is not None and cli_flag.strip():
        return resolve_explicit(cli_flag)

    if env_key:
        env_val = os.environ.get(env_key, "")
        if env_val.strip():
            found = resolve_explicit(env_val)
            if found:
                return found

    in_path = shutil.which(name)
    if in_path:
        return in_path

    common_dirs = _windows_common_dirs() if _is_windows() else _posix_common_dirs()
    for directory in common_dirs:
        found = _search_dir_for_binary(directory, name)
        if found:
            return found

    return None


def _augmented_env() -> dict[str, str]:
    env = dict(os.environ)
    extra_dirs = _windows_common_dirs() if _is_windows() else _posix_common_dirs()
    existing = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    merged: list[str] = []
    for item in [*(str(d) for d in extra_dirs), *existing]:
        if item and item not in merged:
            merged.append(item)
    env["PATH"] = os.pathsep.join(merged)
    return env


def _parse_iso_timestamp(iso_str: str) -> float | None:
    cleaned = iso_str.strip()
    if not cleaned:
        return None
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def format_reset_date(
    reset_value: str | int | float | None,
    now: datetime | None = None,
) -> str:
    """Format an ISO-8601 string or Unix epoch seconds into Chinese countdown + reset clock."""
    if reset_value is None:
        return "--"

    if isinstance(reset_value, str):
        cleaned = reset_value.strip()
        if not cleaned:
            return "--"
        ts = _parse_iso_timestamp(cleaned)
        if ts is None:
            return "--"
    else:
        ts = float(reset_value)

    if ts < 86400:
        return "满额未用"

    ref_now = now if now is not None else datetime.now().astimezone()
    if ref_now.tzinfo is None:
        ref_now = ref_now.astimezone()
    display_tz = ref_now.tzinfo

    delta_seconds = ts - ref_now.timestamp()
    if delta_seconds <= 0:
        return "即将重置"

    total_minutes = int(delta_seconds // 60)
    target_dt = datetime.fromtimestamp(ts, tz=display_tz)
    now_dt = datetime.fromtimestamp(ref_now.timestamp(), tz=display_tz)

    if total_minutes < 60:
        mins = max(1, total_minutes)
        day_str = _format_day_clock(target_dt, now_dt)
        return f"{mins}m后 ({day_str})"

    total_hours = total_minutes // 60
    rem_minutes = total_minutes % 60
    if total_hours < 24:
        dur = f"{total_hours}h{rem_minutes}m" if rem_minutes > 0 else f"{total_hours}h"
        day_str = _format_day_clock(target_dt, now_dt)
        return f"{dur}后 ({day_str})"

    days = total_hours // 24
    rem_hours = total_hours % 24
    dur = f"{days}d{rem_hours}h" if rem_hours > 0 else f"{days}d"
    return f"{dur}后 ({target_dt:%m-%d %H:%M})"


def _format_day_clock(target_dt: datetime, now_dt: datetime) -> str:
    target_date = target_dt.date()
    now_date = now_dt.date()
    if target_date == now_date:
        return f"今天 {target_dt:%H:%M}"
    if target_date == now_date + timedelta(days=1):
        return f"明天 {target_dt:%H:%M}"
    return target_dt.strftime("%m-%d %H:%M")


def _map_antigravity_group_name(raw_name: str) -> str:
    lowered = raw_name.lower()
    if "gemini" in lowered:
        return "Gemini Models"
    if "claude" in lowered:
        return "Claude & GPT"
    return raw_name


def _window_display_label(window: str | None, fallback: str | None) -> str:
    key = (window or "").lower()
    if key == "5h":
        return "5小时"
    if key == "weekly":
        return "周配额"
    return fallback or window or "配额"


def _window_sort_order(window: str | None) -> int:
    key = (window or "").lower()
    if key == "5h":
        return 0
    if key == "weekly":
        return 1
    return 2


def parse_antigravity_usage_json(
    raw_data: str | bytes,
    now: datetime | None = None,
) -> list[QuotaSection]:
    """Parse `agy -p /usage --output-format json` payload into QuotaSections."""
    try:
        root = json.loads(raw_data)
    except (json.JSONDecodeError, TypeError) as exc:
        raise QuotaFetchError(f"Invalid agy JSON: {exc}") from exc

    if not isinstance(root, dict):
        raise QuotaFetchError("Invalid agy JSON: root is not an object")

    status = root.get("status")
    if isinstance(status, str) and status.upper() != "SUCCESS":
        msg = root.get("error") or root.get("response") or status
        raise QuotaFetchError(f"agy /usage failed: {msg}")

    command = root.get("command")
    data_obj = command.get("data") if isinstance(command, dict) else None
    groups = data_obj.get("groups") if isinstance(data_obj, dict) else None
    if not isinstance(groups, list):
        raise QuotaFetchError("Invalid agy JSON: missing command.data.groups")

    sections: list[QuotaSection] = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        raw_name = str(group.get("name") or "Antigravity")
        title = _map_antigravity_group_name(raw_name)
        raw_buckets = group.get("buckets")
        buckets = [b for b in raw_buckets if isinstance(b, dict)] if isinstance(raw_buckets, list) else []
        buckets.sort(key=lambda b: _window_sort_order(b.get("window")))

        rows: list[QuotaRow] = []
        for bucket in buckets:
            window = bucket.get("window")
            label = _window_display_label(
                window if isinstance(window, str) else None,
                bucket.get("name") if isinstance(bucket.get("name"), str) else None,
            )
            fraction_raw = bucket.get("remaining_fraction", 0.0)
            try:
                fraction = float(fraction_raw)
            except (TypeError, ValueError):
                fraction = 0.0
            pct = max(0, min(100, round(fraction * 100.0)))
            reset_raw = bucket.get("reset_time")
            reset_text = format_reset_date(reset_raw if isinstance(reset_raw, str) else "", now=now)
            rows.append(QuotaRow(label=label, remaining_percent=pct, reset_text=reset_text))

        sections.append(
            QuotaSection(
                title=title,
                badge="AGY",
                badge_style=BadgeStyle.BLACK,
                rows=tuple(rows),
            )
        )

    return sections


def _codex_window_label(duration_mins: int | None) -> str:
    if not duration_mins or duration_mins <= 0:
        return "配额"
    if duration_mins == 300:
        return "5小时"
    if duration_mins == 1440:
        return "日配额"
    if duration_mins == 10080:
        return "周配额"
    if duration_mins % 1440 == 0:
        return f"{duration_mins // 1440}d"
    if duration_mins % 60 == 0:
        return f"{duration_mins // 60}h"
    return f"{duration_mins}m"


def _parse_codex_window(window_obj: Any, now: datetime | None) -> tuple[int, QuotaRow] | None:
    if not isinstance(window_obj, dict):
        return None
    used_raw = window_obj.get("usedPercent")
    if used_raw is None or isinstance(used_raw, bool):
        return None
    try:
        used_pct = float(used_raw)
    except (TypeError, ValueError):
        return None
    remaining = max(0, min(100, 100 - round(used_pct)))

    duration_raw = window_obj.get("windowDurationMins")
    duration_mins = int(duration_raw) if isinstance(duration_raw, (int, float)) and not isinstance(duration_raw, bool) else None
    label = _codex_window_label(duration_mins)

    resets_at = window_obj.get("resetsAt")
    reset_text = format_reset_date(resets_at, now=now) if isinstance(resets_at, (int, float)) and not isinstance(resets_at, bool) else "--"
    sort_key = duration_mins if duration_mins is not None else 999999
    return sort_key, QuotaRow(label=label, remaining_percent=remaining, reset_text=reset_text)


def parse_codex_rate_limits_result(
    raw_data: str | bytes,
    now: datetime | None = None,
) -> QuotaSection:
    """Parse Codex `account/rateLimits/read` JSON-RPC response into a QuotaSection."""
    try:
        root = json.loads(raw_data)
    except (json.JSONDecodeError, TypeError) as exc:
        raise QuotaFetchError(f"Invalid codex JSON: {exc}") from exc

    if not isinstance(root, dict):
        raise QuotaFetchError("Invalid codex JSON: root is not an object")

    err = root.get("error")
    if isinstance(err, dict):
        raise QuotaFetchError(f"codex JSON-RPC error: {err.get('message') or 'unknown error'}")

    result_obj = root.get("result") if isinstance(root.get("result"), dict) else root
    rate_limits: dict[str, Any] | None = None
    if isinstance(result_obj.get("rateLimits"), dict):
        rate_limits = result_obj["rateLimits"]
    elif isinstance(result_obj.get("rateLimitsByLimitId"), dict):
        codex_entry = result_obj["rateLimitsByLimitId"].get("codex")
        if isinstance(codex_entry, dict):
            rate_limits = codex_entry

    if rate_limits is None:
        raise QuotaFetchError("Invalid codex JSON: missing rateLimits")

    plan_raw = rate_limits.get("planType")
    if isinstance(plan_raw, str) and plan_raw.strip():
        plan_clean = plan_raw.strip()
        plan_fmt = plan_clean[:1].upper() + plan_clean[1:]
        title = f"Codex ({plan_fmt})"
    else:
        title = "Codex"

    parsed_rows: list[tuple[int, QuotaRow]] = []
    for key in ("secondary", "primary"):
        item = _parse_codex_window(rate_limits.get(key), now=now)
        if item is not None:
            parsed_rows.append(item)

    if not parsed_rows:
        raise QuotaFetchError("Invalid codex JSON: no rate limit windows found")

    parsed_rows.sort(key=lambda pair: pair[0])
    return QuotaSection(
        title=title,
        badge="GPT",
        badge_style=BadgeStyle.RED,
        rows=tuple(row for _, row in parsed_rows),
    )


def fetch_antigravity(binary_path: str, timeout_seconds: int = 30) -> list[QuotaSection]:
    """Run `agy -p /usage --output-format json` and parse its output."""
    cmd = _wrap_command(binary_path, ["-p", "/usage", "--output-format", "json"])
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
            env=_augmented_env(),
            creationflags=_subprocess_creation_flags(),
        )
    except subprocess.TimeoutExpired as exc:
        raise QuotaFetchError(f"agy timed out after {timeout_seconds}s") from exc

    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip()
        raise QuotaFetchError(f"agy exited with {proc.returncode}: {detail}")

    return parse_antigravity_usage_json(proc.stdout)


def fetch_codex(binary_path: str, timeout_seconds: int = 30) -> QuotaSection:
    """Query `codex app-server` over stdio JSON-RPC for account rate limits."""
    cmd = _wrap_command(binary_path, ["app-server"])
    requests = "\n".join([
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "epd-ai-quota", "version": "0.1.0"}}}),
        json.dumps({"jsonrpc": "2.0", "method": "initialized", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read", "params": {}}),
    ]) + "\n"

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_augmented_env(),
        creationflags=_subprocess_creation_flags(),
    )

    result_box: list[QuotaSection | BaseException] = []

    def _communicate() -> None:
        try:
            assert proc.stdin is not None
            assert proc.stdout is not None
            proc.stdin.write(requests)
            proc.stdin.flush()
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict) and obj.get("id") == 2:
                    result_box.append(parse_codex_rate_limits_result(line))
                    return
            stderr_left = proc.stderr.read().strip() if proc.stderr else ""
            result_box.append(
                QuotaFetchError(
                    f"codex app-server closed before rateLimits response"
                    + (f": {stderr_left}" if stderr_left else "")
                )
            )
        except BaseException as exc:  # pragma: no cover - surfaced to caller
            result_box.append(exc)

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(_communicate)
        try:
            future.result(timeout=timeout_seconds)
        except TimeoutError as exc:
            proc.kill()
            proc.wait()
            raise QuotaFetchError(f"codex app-server timed out after {timeout_seconds}s") from exc
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()

    outcome = result_box[0]
    if isinstance(outcome, BaseException):
        raise outcome
    return outcome


def fetch_all_sections(
    agy_flag: str | None = None,
    codex_flag: str | None = None,
    timeout_seconds: int = 30,
) -> tuple[QuotaSection, ...]:
    """Fetch Antigravity and Codex quota sections concurrently with graceful fallback."""

    def _fetch_agy() -> list[QuotaSection]:
        bin_path = resolve_binary("agy", cli_flag=agy_flag, env_key="AGY_BIN")
        if not bin_path:
            raise QuotaFetchError("agy binary not found (set AGY_BIN or pass --agy-bin)")
        return fetch_antigravity(bin_path, timeout_seconds=timeout_seconds)

    def _fetch_codex() -> QuotaSection:
        bin_path = resolve_binary("codex", cli_flag=codex_flag, env_key="CODEX_BIN")
        if not bin_path:
            raise QuotaFetchError("codex binary not found (set CODEX_BIN or pass --codex-bin)")
        return fetch_codex(bin_path, timeout_seconds=timeout_seconds)

    with ThreadPoolExecutor(max_workers=2) as pool:
        agy_future = pool.submit(_fetch_agy)
        codex_future = pool.submit(_fetch_codex)

        sections: list[QuotaSection] = []
        try:
            sections.extend(agy_future.result())
        except Exception as exc:
            print(f"[warn] Antigravity fetch failed: {exc}", file=sys.stderr)
            sections.extend([
                QuotaSection(
                    title="Gemini Models",
                    badge="AGY",
                    badge_style=BadgeStyle.BLACK,
                    rows=(QuotaRow(label="状态", remaining_percent=0, reset_text="暂不可用"),),
                ),
                QuotaSection(
                    title="Claude & GPT",
                    badge="AGY",
                    badge_style=BadgeStyle.BLACK,
                    rows=(QuotaRow(label="状态", remaining_percent=0, reset_text="暂不可用"),),
                ),
            ])

        try:
            sections.append(codex_future.result())
        except Exception as exc:
            print(f"[warn] Codex fetch failed: {exc}", file=sys.stderr)
            sections.append(
                QuotaSection(
                    title="Codex",
                    badge="GPT",
                    badge_style=BadgeStyle.RED,
                    rows=(QuotaRow(label="状态", remaining_percent=0, reset_text="暂不可用"),),
                )
            )

    return tuple(sections)
