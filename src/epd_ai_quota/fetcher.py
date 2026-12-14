"""Cross-platform quota fetching and parsing for Antigravity (agy) and Codex."""

from __future__ import annotations

import ctypes
import json
import math
import os
import queue
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import IO, Any

from .cursor import fetch_cursor
from .gemini import (
    build_gemini_daily_row,
    default_gemini_baseline_path,
    load_gemini_baseline,
    reconcile_gemini_baseline,
    save_gemini_baseline,
)
from .models import (
    BadgeStyle,
    ProviderFailure,
    QuotaFetchError,
    QuotaFetchResult,
    QuotaRow,
    QuotaSection,
)

DEFAULT_AGY_TIMEOUT_SECONDS = 60
DEFAULT_CODEX_TIMEOUT_SECONDS = 30
_STDERR_TAIL_BYTES = 2048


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


def _parse_antigravity_usage_with_weekly(
    raw_data: str | bytes,
    now: datetime | None = None,
) -> tuple[list[QuotaSection], tuple[float, float | None] | None]:
    """Parse `agy -p /usage --output-format json` payload into QuotaSections and Gemini weekly meta."""
    try:
        root = json.loads(raw_data)
    except (json.JSONDecodeError, TypeError) as exc:
        raise QuotaFetchError(f"Invalid agy JSON: {exc}", reason="invalid-payload") from exc

    if not isinstance(root, dict):
        raise QuotaFetchError("Invalid agy JSON: root is not an object", reason="invalid-payload")

    status = root.get("status")
    if isinstance(status, str) and status.upper() != "SUCCESS":
        msg = root.get("error") or root.get("response") or status
        raise QuotaFetchError(f"agy /usage failed: {msg}", reason="provider-error")

    command = root.get("command")
    data_obj = command.get("data") if isinstance(command, dict) else None
    groups = data_obj.get("groups") if isinstance(data_obj, dict) else None
    if not isinstance(groups, list):
        raise QuotaFetchError("Invalid agy JSON: missing command.data.groups", reason="invalid-payload")

    sections: list[QuotaSection] = []
    gemini_weekly: tuple[float, float | None] | None = None
    for group in groups:
        if not isinstance(group, dict):
            raise QuotaFetchError("Invalid agy JSON: group entry is not an object", reason="invalid-payload")
        raw_name = str(group.get("name") or "Antigravity")
        title = _map_antigravity_group_name(raw_name)
        raw_buckets = group.get("buckets")
        if not isinstance(raw_buckets, list):
            raise QuotaFetchError(
                f"Invalid agy JSON: group {title!r} missing buckets list",
                reason="invalid-payload",
            )
        buckets: list[dict[str, Any]] = []
        for bucket in raw_buckets:
            if not isinstance(bucket, dict):
                raise QuotaFetchError(
                    f"Invalid agy JSON: group {title!r} contains non-object bucket",
                    reason="invalid-payload",
                )
            buckets.append(bucket)
        buckets.sort(key=lambda b: _window_sort_order(b.get("window")))

        rows: list[QuotaRow] = []
        for bucket in buckets:
            window = bucket.get("window")
            window_str = window if isinstance(window, str) else None
            label = _window_display_label(
                window_str,
                bucket.get("name") if isinstance(bucket.get("name"), str) else None,
            )
            fraction_raw = bucket.get("remaining_fraction")
            if (
                fraction_raw is None
                or isinstance(fraction_raw, bool)
                or not isinstance(fraction_raw, (int, float))
                or not math.isfinite(float(fraction_raw))
            ):
                raise QuotaFetchError(
                    f"Invalid agy JSON: group {title!r} bucket {label!r} has invalid remaining_fraction: {fraction_raw!r}",
                    reason="invalid-payload",
                )
            fraction = float(fraction_raw)
            if fraction < 0.0 or fraction > 1.0:
                raise QuotaFetchError(
                    f"Invalid agy JSON: group {title!r} bucket {label!r} remaining_fraction out of [0, 1]: {fraction_raw!r}",
                    reason="invalid-payload",
                )
            pct = max(0, min(100, round(fraction * 100.0)))
            reset_raw = bucket.get("reset_time")
            reset_str = reset_raw if isinstance(reset_raw, str) else ""
            reset_text = format_reset_date(reset_str, now=now)
            if title == "Gemini Models" and (window_str or "").lower() == "weekly":
                gemini_weekly = (fraction, _parse_iso_timestamp(reset_str))
            rows.append(QuotaRow(label=label, remaining_percent=pct, reset_text=reset_text))

        if not rows:
            raise QuotaFetchError(
                f"Invalid agy JSON: group {title!r} has no valid quota rows",
                reason="invalid-payload",
            )

        sections.append(
            QuotaSection(
                title=title,
                badge="AGY",
                badge_style=BadgeStyle.BLACK,
                rows=tuple(rows),
            )
        )

    if not sections:
        raise QuotaFetchError("Invalid agy JSON: no quota groups found", reason="invalid-payload")

    return sections, gemini_weekly


def parse_antigravity_usage_json(
    raw_data: str | bytes,
    now: datetime | None = None,
) -> list[QuotaSection]:
    """Parse `agy -p /usage --output-format json` payload into QuotaSections."""
    sections, _ = _parse_antigravity_usage_with_weekly(raw_data, now=now)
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


def _parse_codex_window(
    window_obj: Any,
    window_name: str,
    now: datetime | None,
) -> tuple[int, QuotaRow] | None:
    if window_obj is None:
        return None
    if not isinstance(window_obj, dict):
        raise QuotaFetchError(
            f"Invalid codex JSON: {window_name} window is not an object",
            reason="invalid-payload",
        )
    used_raw = window_obj.get("usedPercent")
    if (
        used_raw is None
        or isinstance(used_raw, bool)
        or not isinstance(used_raw, (int, float))
        or not math.isfinite(float(used_raw))
    ):
        raise QuotaFetchError(
            f"Invalid codex JSON: {window_name}.usedPercent is invalid: {used_raw!r}",
            reason="invalid-payload",
        )
    used_pct = float(used_raw)
    if used_pct < 0.0 or used_pct > 100.0:
        raise QuotaFetchError(
            f"Invalid codex JSON: {window_name}.usedPercent out of [0, 100]: {used_raw!r}",
            reason="invalid-payload",
        )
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
        raise QuotaFetchError(f"Invalid codex JSON: {exc}", reason="invalid-payload") from exc

    if not isinstance(root, dict):
        raise QuotaFetchError("Invalid codex JSON: root is not an object", reason="invalid-payload")

    err = root.get("error")
    if isinstance(err, dict):
        raise QuotaFetchError(
            f"codex JSON-RPC error: {err.get('message') or 'unknown error'}",
            reason="provider-error",
        )

    result_obj = root.get("result") if isinstance(root.get("result"), dict) else root
    rate_limits: dict[str, Any] | None = None
    if isinstance(result_obj.get("rateLimits"), dict):
        rate_limits = result_obj["rateLimits"]
    elif isinstance(result_obj.get("rateLimitsByLimitId"), dict):
        codex_entry = result_obj["rateLimitsByLimitId"].get("codex")
        if isinstance(codex_entry, dict):
            rate_limits = codex_entry

    if rate_limits is None:
        raise QuotaFetchError("Invalid codex JSON: missing rateLimits", reason="invalid-payload")

    plan_raw = rate_limits.get("planType")
    if isinstance(plan_raw, str) and plan_raw.strip():
        plan_clean = plan_raw.strip()
        plan_fmt = plan_clean[:1].upper() + plan_clean[1:]
        title = f"Codex ({plan_fmt})"
    else:
        title = "Codex"

    parsed_rows: list[tuple[int, QuotaRow]] = []
    for key in ("secondary", "primary"):
        item = _parse_codex_window(rate_limits.get(key), key, now=now)
        if item is not None:
            parsed_rows.append(item)

    if not parsed_rows:
        raise QuotaFetchError("Invalid codex JSON: no rate limit windows found", reason="invalid-payload")

    parsed_rows.sort(key=lambda pair: pair[0])
    return QuotaSection(
        title=title,
        badge="GPT",
        badge_style=BadgeStyle.RED,
        rows=tuple(row for _, row in parsed_rows),
    )


_CREATE_SUSPENDED = 0x00000004
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_TH32CS_SNAPTHREAD = 0x00000004
_THREAD_SUSPEND_RESUME = 0x0002
_kernel32_cache: Any = None


def _get_kernel32() -> Any:
    """Return a configured kernel32 WinDLL instance with explicit 64-bit types."""
    global _kernel32_cache
    if _kernel32_cache is not None:
        return _kernel32_cache

    from ctypes import wintypes

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class _THREADENTRY32(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ThreadID", wintypes.DWORD),
            ("th32OwnerProcessID", wintypes.DWORD),
            ("tpBasePri", wintypes.LONG),
            ("tpDeltaPri", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE

    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL

    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL

    kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateJobObject.restype = wintypes.BOOL

    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE

    kernel32.Thread32First.argtypes = [wintypes.HANDLE, ctypes.POINTER(_THREADENTRY32)]
    kernel32.Thread32First.restype = wintypes.BOOL

    kernel32.Thread32Next.argtypes = [wintypes.HANDLE, ctypes.POINTER(_THREADENTRY32)]
    kernel32.Thread32Next.restype = wintypes.BOOL

    kernel32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenThread.restype = wintypes.HANDLE

    kernel32.ResumeThread.argtypes = [wintypes.HANDLE]
    kernel32.ResumeThread.restype = wintypes.DWORD

    _kernel32_cache = (
        kernel32,
        _JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
        _THREADENTRY32,
        wintypes.HANDLE(-1).value,
    )
    return _kernel32_cache


class _WindowsProcessJob:
    """Manage a Windows Job Object so a subprocess and all descendants terminate together."""

    def __init__(self) -> None:
        kernel32, ext_info_cls, thread_entry_cls, invalid_handle = _get_kernel32()
        self._kernel32 = kernel32
        self._thread_entry_cls = thread_entry_cls
        self._invalid_handle = invalid_handle

        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            err = ctypes.WinError(ctypes.get_last_error())
            raise QuotaFetchError(f"CreateJobObjectW failed: {err}", reason="launch-error")
        self._handle: int | None = int(handle)

        try:
            info = ext_info_cls()
            info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = kernel32.SetInformationJobObject(
                self._handle,
                _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                err = ctypes.WinError(ctypes.get_last_error())
                raise QuotaFetchError(f"SetInformationJobObject failed: {err}", reason="launch-error")
        except Exception:
            self.terminate_and_close()
            raise

    def assign(self, proc: subprocess.Popen[Any]) -> None:
        """Assign a suspended process to this job object; kills the process on failure."""
        assert self._handle is not None
        ok = self._kernel32.AssignProcessToJobObject(self._handle, int(proc._handle))  # type: ignore[attr-defined]
        if not ok:
            err = ctypes.WinError(ctypes.get_last_error())
            try:
                proc.kill()
                proc.wait(timeout=2.0)
            except (OSError, subprocess.TimeoutExpired):
                pass
            self.terminate_and_close()
            raise QuotaFetchError(
                f"AssignProcessToJobObject failed for pid {proc.pid}: {err}",
                reason="launch-error",
            )

    def resume_process(self, pid: int) -> None:
        """Resume suspended threads belonging to `pid` after job assignment."""
        snap = self._kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPTHREAD, 0)
        if not snap or int(snap) == self._invalid_handle:
            err = ctypes.WinError(ctypes.get_last_error())
            self.terminate_and_close()
            raise QuotaFetchError(f"CreateToolhelp32Snapshot failed: {err}", reason="launch-error")

        resumed = 0
        try:
            entry = self._thread_entry_cls()
            entry.dwSize = ctypes.sizeof(self._thread_entry_cls)
            has_next = self._kernel32.Thread32First(snap, ctypes.byref(entry))
            while has_next:
                if int(entry.th32OwnerProcessID) == pid:
                    hthread = self._kernel32.OpenThread(_THREAD_SUSPEND_RESUME, False, entry.th32ThreadID)
                    if hthread:
                        try:
                            prev_count = self._kernel32.ResumeThread(hthread)
                            if prev_count == 0xFFFFFFFF:
                                err = ctypes.WinError(ctypes.get_last_error())
                                raise QuotaFetchError(
                                    f"ResumeThread failed for pid {pid} tid {entry.th32ThreadID}: {err}",
                                    reason="launch-error",
                                )
                            resumed += 1
                        finally:
                            self._kernel32.CloseHandle(hthread)
                has_next = self._kernel32.Thread32Next(snap, ctypes.byref(entry))
        except Exception:
            self.terminate_and_close()
            raise
        finally:
            self._kernel32.CloseHandle(snap)

        if resumed == 0:
            self.terminate_and_close()
            raise QuotaFetchError(
                f"No suspended thread found to resume for pid {pid}",
                reason="launch-error",
            )

    def terminate_and_close(self) -> None:
        """Terminate all processes in the job and close the job handle."""
        if self._handle is None:
            return
        handle = self._handle
        self._handle = None
        try:
            self._kernel32.TerminateJobObject(handle, 1)
        finally:
            self._kernel32.CloseHandle(handle)


class _PosixProcessGroup:
    """Manage a POSIX process group so a subprocess and its descendants terminate together."""

    def __init__(self, proc: subprocess.Popen[Any]) -> None:
        self._proc = proc
        self._closed = False

    def terminate_and_close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            os.killpg(self._proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            if self._proc.poll() is None:
                try:
                    self._proc.kill()
                except OSError:
                    pass


def _launch_managed_process(
    cmd: list[str],
    *,
    stdin: Any,
    stdout: Any,
    stderr: Any,
    env: dict[str, str],
    text: bool = False,
) -> tuple[subprocess.Popen[Any], _WindowsProcessJob | _PosixProcessGroup]:
    """Launch a subprocess inside an OS process-tree lifetime boundary."""
    if _is_windows():
        job = _WindowsProcessJob()
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=stdin,
                stdout=stdout,
                stderr=stderr,
                text=text,
                encoding="utf-8" if text else None,
                errors="replace" if text else None,
                env=env,
                creationflags=_subprocess_creation_flags() | _CREATE_SUSPENDED,
            )
        except OSError as exc:
            job.terminate_and_close()
            raise QuotaFetchError(f"Failed to launch {cmd[0]}: {exc}", reason="launch-error") from exc
        job.assign(proc)
        job.resume_process(proc.pid)
        return proc, job

    try:
        proc = subprocess.Popen(
            cmd,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            text=text,
            encoding="utf-8" if text else None,
            errors="replace" if text else None,
            env=env,
            start_new_session=True,
        )
    except OSError as exc:
        raise QuotaFetchError(f"Failed to launch {cmd[0]}: {exc}", reason="launch-error") from exc
    return proc, _PosixProcessGroup(proc)


def _reap_process(proc: subprocess.Popen[Any]) -> None:
    if proc.poll() is None:
        try:
            proc.wait(timeout=2.0)
        except (OSError, subprocess.TimeoutExpired):
            pass


def _read_temp_tail(tmp_file: IO[bytes], max_bytes: int = _STDERR_TAIL_BYTES) -> str:
    tmp_file.flush()
    tmp_file.seek(0, os.SEEK_END)
    size = tmp_file.tell()
    tmp_file.seek(max(0, size - max_bytes), os.SEEK_SET)
    return tmp_file.read().decode("utf-8", errors="replace").strip()


def fetch_antigravity(
    binary_path: str,
    timeout_seconds: int = DEFAULT_AGY_TIMEOUT_SECONDS,
    *,
    daily_baseline_path: Path | None = None,
    now: datetime | None = None,
) -> list[QuotaSection]:
    """Run `agy -p /usage --output-format json` and parse its output."""
    cmd = _wrap_command(binary_path, ["-p", "/usage", "--output-format", "json"])
    # Skip agy's update check before touching last_check.timestamp / --bg-updater; agy checks exact == "true".
    agy_env = _augmented_env()
    agy_env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    with (
        tempfile.TemporaryFile(mode="w+b") as stdout_file,
        tempfile.TemporaryFile(mode="w+b") as stderr_file,
    ):
        proc, tree = _launch_managed_process(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=stdout_file,
            stderr=stderr_file,
            env=agy_env,
            text=False,
        )
        try:
            try:
                returncode = proc.wait(timeout=timeout_seconds)
            except subprocess.TimeoutExpired as exc:
                tree.terminate_and_close()
                _reap_process(proc)
                raise QuotaFetchError(
                    f"agy timed out after {timeout_seconds}s",
                    reason="timeout",
                ) from exc
        finally:
            tree.terminate_and_close()
            _reap_process(proc)

        if returncode != 0:
            detail = _read_temp_tail(stderr_file) or _read_temp_tail(stdout_file)
            raise QuotaFetchError(
                f"agy exited with {returncode}: {detail}",
                reason="provider-error",
            )

        stdout_file.flush()
        stdout_file.seek(0)
        stdout_text = stdout_file.read().decode("utf-8", errors="replace")

    sections, gemini_weekly = _parse_antigravity_usage_with_weekly(stdout_text, now=now)
    if gemini_weekly is not None:
        current_fraction, current_reset_ts = gemini_weekly
        baseline_file = daily_baseline_path or default_gemini_baseline_path()
        ref_now = now if now is not None else datetime.now().astimezone()
        if ref_now.tzinfo is None:
            ref_now = ref_now.astimezone()
        prev_baseline = load_gemini_baseline(baseline_file)
        baseline = reconcile_gemini_baseline(
            prev_baseline,
            current_fraction=current_fraction,
            current_reset_ts=current_reset_ts,
            now=ref_now,
        )
        save_gemini_baseline(baseline_file, baseline)
        daily_row = build_gemini_daily_row(
            current_fraction=current_fraction,
            day_start_fraction=baseline.day_start_fraction,
            reset_ts=current_reset_ts,
            day_start_at=baseline.day_start_at,
            now=ref_now,
        )
        sections = [
            replace(section, rows=(*section.rows, daily_row))
            if section.title == "Gemini Models"
            else section
            for section in sections
        ]

    return sections


def fetch_codex(
    binary_path: str,
    timeout_seconds: int = DEFAULT_CODEX_TIMEOUT_SECONDS,
) -> QuotaSection:
    """Query `codex app-server` over stdio JSON-RPC for account rate limits."""
    cmd = _wrap_command(binary_path, ["app-server"])
    requests = "\n".join([
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "epd-ai-quota", "version": "0.1.0"}}}),
        json.dumps({"jsonrpc": "2.0", "method": "initialized", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read", "params": {}}),
    ]) + "\n"

    with tempfile.TemporaryFile(mode="w+b") as stderr_file:
        proc, tree = _launch_managed_process(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr_file,
            env=_augmented_env(),
            text=True,
        )
        line_queue: queue.Queue[tuple[str, str | BaseException | None]] = queue.Queue()

        def _read_stdout() -> None:
            try:
                assert proc.stdout is not None
                for raw_line in iter(proc.stdout.readline, ""):
                    line_queue.put(("line", raw_line))
                line_queue.put(("eof", None))
            except BaseException as exc:  # pragma: no cover - surfaced to caller
                line_queue.put(("error", exc))

        reader = threading.Thread(
            target=_read_stdout,
            name="codex-stdout-reader",
            daemon=True,
        )
        reader_started = False
        deadline = time.monotonic() + timeout_seconds
        try:
            reader.start()
            reader_started = True
            assert proc.stdin is not None
            try:
                proc.stdin.write(requests)
                proc.stdin.flush()
            except OSError:
                pass

            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise QuotaFetchError(
                        f"codex app-server timed out after {timeout_seconds}s",
                        reason="timeout",
                    )
                try:
                    kind, payload = line_queue.get(timeout=remaining)
                except queue.Empty as exc:
                    raise QuotaFetchError(
                        f"codex app-server timed out after {timeout_seconds}s",
                        reason="timeout",
                    ) from exc

                if kind == "error":
                    assert isinstance(payload, BaseException)
                    raise QuotaFetchError(
                        f"codex app-server read failed: {payload}",
                        reason="provider-error",
                    ) from payload
                if kind == "eof":
                    stderr_tail = _read_temp_tail(stderr_file)
                    raise QuotaFetchError(
                        "codex app-server closed before rateLimits response"
                        + (f": {stderr_tail}" if stderr_tail else ""),
                        reason="provider-error",
                    )

                assert isinstance(payload, str)
                line = payload.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict) and obj.get("id") == 2:
                    return parse_codex_rate_limits_result(line)
        finally:
            tree.terminate_and_close()
            if reader_started:
                reader.join(timeout=2.0)
            _reap_process(proc)
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            if proc.stdout is not None and (not reader_started or not reader.is_alive()):
                try:
                    proc.stdout.close()
                except OSError:
                    pass


ProviderFetcher = Callable[[], list[QuotaSection]]


def fetch_providers(
    specs: Sequence[tuple[str, ProviderFetcher]],
) -> QuotaFetchResult:
    """Run named provider fetchers concurrently and aggregate sections/failures in order."""
    if not specs:
        return QuotaFetchResult(sections=(), failures=())

    def _run_one(
        provider: str,
        fn: ProviderFetcher,
    ) -> tuple[str, list[QuotaSection], ProviderFailure | None, float]:
        t0 = time.monotonic()
        try:
            return provider, fn(), None, time.monotonic() - t0
        except QuotaFetchError as exc:
            return provider, [], ProviderFailure(provider, exc.reason, str(exc)), time.monotonic() - t0
        except Exception as exc:
            return provider, [], ProviderFailure(provider, "provider-error", str(exc)), time.monotonic() - t0

    with ThreadPoolExecutor(max_workers=len(specs)) as pool:
        futures = [pool.submit(_run_one, provider, fn) for provider, fn in specs]
        outcomes = [fut.result() for fut in futures]

    sections: list[QuotaSection] = []
    failures: list[ProviderFailure] = []
    for provider, provider_sections, failure, elapsed in outcomes:
        if failure is not None:
            print(
                f"[warn] {provider} failed ({failure.reason}, {elapsed:.1f}s): {failure.detail}",
                file=sys.stderr,
            )
            failures.append(failure)
        else:
            print(f"[fetch] {provider} ok ({elapsed:.1f}s)", file=sys.stderr)
            sections.extend(provider_sections)

    return QuotaFetchResult(sections=tuple(sections), failures=tuple(failures))


def _fetch_agy_provider(
    agy_flag: str | None,
    timeout_seconds: int,
    *,
    gemini_only: bool = False,
) -> list[QuotaSection]:
    bin_path = resolve_binary("agy", cli_flag=agy_flag, env_key="AGY_BIN")
    if not bin_path:
        raise QuotaFetchError(
            "agy binary not found (set AGY_BIN or pass --agy-bin)",
            reason="missing-binary",
        )
    sections = fetch_antigravity(bin_path, timeout_seconds=timeout_seconds)
    if not gemini_only:
        return sections
    gemini = [s for s in sections if s.title == "Gemini Models"]
    if not gemini:
        raise QuotaFetchError(
            "agy /usage output missing 'Gemini Models' section",
            reason="invalid-payload",
        )
    return gemini


def _fetch_codex_provider(
    codex_flag: str | None,
    timeout_seconds: int,
) -> list[QuotaSection]:
    bin_path = resolve_binary("codex", cli_flag=codex_flag, env_key="CODEX_BIN")
    if not bin_path:
        raise QuotaFetchError(
            "codex binary not found (set CODEX_BIN or pass --codex-bin)",
            reason="missing-binary",
        )
    return [fetch_codex(bin_path, timeout_seconds=timeout_seconds)]


def fetch_all_sections(
    agy_flag: str | None = None,
    codex_flag: str | None = None,
    timeout_seconds: int | None = None,
) -> QuotaFetchResult:
    """Fetch Antigravity and Codex quota sections concurrently with typed failure tracking."""
    agy_timeout = timeout_seconds if timeout_seconds is not None else DEFAULT_AGY_TIMEOUT_SECONDS
    codex_timeout = timeout_seconds if timeout_seconds is not None else DEFAULT_CODEX_TIMEOUT_SECONDS
    return fetch_providers([
        ("agy", lambda: _fetch_agy_provider(agy_flag, agy_timeout)),
        ("codex", lambda: _fetch_codex_provider(codex_flag, codex_timeout)),
    ])


def fetch_work_sections(
    agy_flag: str | None = None,
    codex_flag: str | None = None,
    timeout_seconds: int | None = None,
) -> QuotaFetchResult:
    """Fetch Gemini Models (AGY), Cursor Enterprise, and Codex sections concurrently."""
    agy_timeout = timeout_seconds if timeout_seconds is not None else DEFAULT_AGY_TIMEOUT_SECONDS
    codex_timeout = timeout_seconds if timeout_seconds is not None else DEFAULT_CODEX_TIMEOUT_SECONDS
    cursor_timeout = timeout_seconds if timeout_seconds is not None else DEFAULT_CODEX_TIMEOUT_SECONDS
    return fetch_providers([
        ("agy", lambda: _fetch_agy_provider(agy_flag, agy_timeout, gemini_only=True)),
        ("cursor", lambda: [fetch_cursor(timeout_seconds=cursor_timeout)]),
        ("codex", lambda: _fetch_codex_provider(codex_flag, codex_timeout)),
    ])
