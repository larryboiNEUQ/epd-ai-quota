from __future__ import annotations

import argparse
from datetime import datetime
import os
from pathlib import Path
import subprocess
import sys
import time


MAX_LOG_BYTES = 1_048_576
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


def _iso_now() -> str:
    return datetime.now().astimezone().isoformat()


def _parse_args(argv: list[str] | None = None) -> tuple[str, str, str, list[str]]:
    parser = argparse.ArgumentParser(
        description="Run a scheduled refresh command without a console window and log output."
    )
    parser.add_argument("--executable", required=True)
    parser.add_argument("--working-dir", required=True)
    parser.add_argument("--log-file", required=True)
    parser.add_argument("target_args", nargs=argparse.REMAINDER)

    parsed = parser.parse_args(argv)
    target_args = list(parsed.target_args)
    if target_args and target_args[0] == "--":
        target_args = target_args[1:]
    return parsed.executable, parsed.working_dir, parsed.log_file, target_args


def main(argv: list[str] | None = None) -> int:
    executable, working_dir, raw_log_file, target_args = _parse_args(argv)

    log_file = Path(raw_log_file).expanduser().resolve()
    log_file.parent.mkdir(parents=True, exist_ok=True)
    if log_file.is_file() and log_file.stat().st_size > MAX_LOG_BYTES:
        os.replace(log_file, f"{log_file}.1")

    cmd_preview = f"{executable} {' '.join(target_args)}" if target_args else executable
    creationflags = CREATE_NO_WINDOW if sys.platform == "win32" else 0

    start_wall = _iso_now()
    start_mono = time.monotonic()
    exit_code = 1

    with log_file.open("a", encoding="utf-8", errors="replace") as log_fh:
        log_fh.write(f"[{start_wall}] START {cmd_preview}\n")
        log_fh.flush()
        try:
            result = subprocess.run(
                [executable, *target_args],
                cwd=working_dir,
                stdin=subprocess.DEVNULL,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                creationflags=creationflags,
            )
            exit_code = result.returncode
        except OSError as exc:
            log_fh.write(f"[{_iso_now()}] LAUNCH_ERROR {exc}\n")
            exit_code = 1

        elapsed = time.monotonic() - start_mono
        log_fh.write(f"[{_iso_now()}] END exit={exit_code} elapsed={elapsed:.1f}s\n")
        log_fh.flush()

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
