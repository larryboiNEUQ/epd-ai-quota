"""Command-line interface for epd-ai-quota."""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime
from pathlib import Path
from typing import Sequence

from .ble import BleUploadError, upload_image_over_ble
from .fetcher import fetch_all_sections
from .models import BatteryReading, CliOptions, DashboardSnapshot, RenderedEpdImage
from .renderer import EpdRenderer


def _positive_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid integer: {raw!r}") from exc
    if value <= 0:
        raise argparse.ArgumentTypeError("timeout must be a positive integer")
    return value


def _parse_battery(raw: str) -> BatteryReading:
    parsed = BatteryReading.parse(raw)
    if parsed is None:
        raise argparse.ArgumentTypeError("battery label cannot be empty")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="epd-quota",
        description="Render AI quotas (Antigravity + Codex) and upload to 400x300 BWR EPD-nRF5",
    )
    parser.add_argument("--device", default="NRF_EPD_7836", help="BLE peripheral name to scan (default: NRF_EPD_7836)")
    parser.add_argument("--preview", dest="preview_path", default=None, help="Save rendered 400x300 BWR PNG preview")
    parser.add_argument("--preview-only", action="store_true", help="Fetch quotas and write PNG preview without BLE upload")
    parser.add_argument("--battery", type=_parse_battery, default=None, help="Optional manual battery label (e.g. 2.9V or 95%%)")
    parser.add_argument("--agy-bin", default=None, help="Explicit path to agy binary (or AGY_BIN env)")
    parser.add_argument("--codex-bin", default=None, help="Explicit path to codex binary (or CODEX_BIN env)")
    parser.add_argument("--timeout", type=_positive_int, default=30, help="Subprocess & BLE scan/phase timeout in seconds (default: 30)")
    return parser


def parse_args(argv: Sequence[str] | None = None) -> CliOptions:
    ns = build_parser().parse_args(list(argv) if argv is not None else None)
    preview_path = ns.preview_path
    if ns.preview_only and not preview_path:
        preview_path = "preview.png"
    return CliOptions(
        device_name=ns.device,
        preview_path=preview_path,
        preview_only=ns.preview_only,
        battery=ns.battery,
        agy_bin=ns.agy_bin,
        codex_bin=ns.codex_bin,
        timeout_seconds=ns.timeout,
    )


def write_preview_png(png_bytes: bytes, path: str) -> Path:
    dest = Path(path).expanduser()
    if dest.parent and str(dest.parent) != ".":
        dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(png_bytes)
    return dest


def main(argv: Sequence[str] | None = None) -> int:
    options = parse_args(argv)
    sections = fetch_all_sections(
        agy_flag=options.agy_bin,
        codex_flag=options.codex_bin,
        timeout_seconds=options.timeout_seconds,
    )
    renderer = EpdRenderer()

    if options.preview_only:
        snapshot = DashboardSnapshot(
            generated_at=datetime.now().astimezone(),
            sections=sections,
            battery=options.battery,
            device_name=options.device_name,
            rssi=None,
        )
        rendered = renderer.render(snapshot)
        assert options.preview_path is not None
        out_path = write_preview_png(rendered.png_bytes, options.preview_path)
        print(f"Preview written to {out_path} ({len(rendered.bw_bytes)}B BW + {len(rendered.red_bytes)}B Red)")
        return 0

    def _provide_image(rssi: int | None, ble_battery: BatteryReading | None) -> RenderedEpdImage:
        snapshot = DashboardSnapshot(
            generated_at=datetime.now().astimezone(),
            sections=sections,
            battery=ble_battery or options.battery,
            device_name=options.device_name,
            rssi=rssi,
        )
        rendered = renderer.render(snapshot)
        if options.preview_path:
            out_path = write_preview_png(rendered.png_bytes, options.preview_path)
            print(f"[preview] Saved {out_path}", file=sys.stderr)
        return rendered

    try:
        asyncio.run(
            upload_image_over_ble(
                device_name=options.device_name,
                image_provider=_provide_image,
                timeout_seconds=options.timeout_seconds,
            )
        )
    except BleUploadError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(f"EPD updated successfully ({options.device_name}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
