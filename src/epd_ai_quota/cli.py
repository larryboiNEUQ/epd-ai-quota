"""Command-line interface for epd-ai-quota / epd-screen."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import math
import sys
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from .ble import BleUploadError, set_firmware_mode_over_ble, upload_image_over_ble
from .config import ConfigError, load_config
from .fetcher import QuotaFetchError
from .imaging import render_static_image
from .models import (
    BatteryReading,
    CliOptions,
    DynamicPageTarget,
    FirmwareDisplayMode,
    FirmwareModeTarget,
    ImageFit,
    RefreshPolicy,
    RefreshState,
    RenderedEpdImage,
    StaticImageTarget,
)
from .pages import PageContext, list_pages, resolve_page
from .state import (
    default_state_path,
    evaluate_hash_refresh,
    evaluate_quota_refresh,
    load_refresh_state,
    save_refresh_state,
)

DEFAULT_DEVICE_NAME = "NRF_EPD_7836"
DEFAULT_TIMEOUT_SECONDS = 30
DEFAULT_PAGE_NAME = "quota"
DEFAULT_MIN_DELTA_PCT = 3
DEFAULT_MIN_DELTA_DOLLARS = 0.0
DEFAULT_MAX_AGE_SECONDS = 0


def _positive_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid integer: {raw!r}") from exc
    if value <= 0:
        raise argparse.ArgumentTypeError("value must be a positive integer")
    return value


def _non_negative_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid integer: {raw!r}") from exc
    if value < 0:
        raise argparse.ArgumentTypeError("value must be a non-negative integer")
    return value


def _positive_float(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid number: {raw!r}") from exc
    if not math.isfinite(value) or value <= 0.0:
        raise argparse.ArgumentTypeError("contrast must be positive")
    return value


def _non_negative_float(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid number: {raw!r}") from exc
    if not math.isfinite(value) or value < 0.0:
        raise argparse.ArgumentTypeError("value must be a finite non-negative number")
    return value


def _parse_battery(raw: str) -> BatteryReading:
    parsed = BatteryReading.parse(raw)
    if parsed is None:
        raise argparse.ArgumentTypeError("battery label cannot be empty")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="epd-quota",
        description="Multi-page 400x300 BWR EPD-nRF5 hub (quotas, static images, firmware calendar/clock)",
    )
    parser.add_argument("--page", default=None, help="Dynamic page to render (default: quota)")
    parser.add_argument("--list-pages", action="store_true", help="List available dynamic pages and exit")
    parser.add_argument("--image", default=None, help="Render and upload a local static image file")
    parser.add_argument("--no-dither", action="store_true", help="Disable Lab Floyd-Steinberg dithering for --image")
    parser.add_argument(
        "--fit",
        choices=[fit.value for fit in ImageFit],
        default=ImageFit.COVER.value,
        help="Image resize/crop mode for --image (default: cover)",
    )
    parser.add_argument(
        "--contrast",
        type=_positive_float,
        default=1.1,
        help="Contrast factor for --image before quantization (default: 1.1)",
    )
    parser.add_argument(
        "--firmware-mode",
        choices=["calendar", "clock"],
        default=None,
        help="Switch EPD-nRF5 built-in firmware mode via 0x20 SET_TIME",
    )
    parser.add_argument("--device", default=None, help=f"BLE peripheral name to scan (default: {DEFAULT_DEVICE_NAME})")
    parser.add_argument("--preview", dest="preview_path", default=None, help="Save rendered 400x300 BWR PNG preview")
    parser.add_argument("--preview-only", action="store_true", help="Render PNG preview without BLE upload")
    parser.add_argument("--battery", type=_parse_battery, default=None, help="Optional manual battery label (e.g. 2.9V or 95%%)")
    parser.add_argument("--agy-bin", default=None, help="Explicit path to agy binary (or AGY_BIN env)")
    parser.add_argument("--codex-bin", default=None, help="Explicit path to codex binary (or CODEX_BIN env)")
    parser.add_argument("--config", dest="config_path", default=None, help="Path to TOML config (default: ~/.config/epd-ai-quota/config.toml)")
    parser.add_argument("--timeout", type=_positive_int, default=None, help=f"Subprocess & BLE timeout in seconds (default: {DEFAULT_TIMEOUT_SECONDS})")
    parser.add_argument(
        "--if-changed",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Only connect BLE and refresh EPD when screen content changed meaningfully",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Always refresh EPD even when --if-changed is enabled",
    )
    parser.add_argument(
        "--min-delta",
        type=_non_negative_int,
        default=None,
        help=f"Minimum quota percentage change to trigger refresh with --if-changed (default: {DEFAULT_MIN_DELTA_PCT})",
    )
    parser.add_argument(
        "--min-delta-dollars",
        type=_non_negative_float,
        default=None,
        help=f"Minimum dollar spend change to trigger refresh with --if-changed; 0 disables (default: {DEFAULT_MIN_DELTA_DOLLARS:g})",
    )
    parser.add_argument(
        "--max-age",
        type=_non_negative_int,
        default=None,
        help=f"Max seconds before forcing quota heartbeat refresh with --if-changed; 0 disables (default: {DEFAULT_MAX_AGE_SECONDS})",
    )
    parser.add_argument(
        "--state-file",
        default=None,
        help="Override persisted screen state JSON path (default: ~/.cache/epd-ai-quota/<device>.json)",
    )
    return parser


def parse_args(argv: Sequence[str] | None = None) -> CliOptions:
    parser = build_parser()
    ns = parser.parse_args(list(argv) if argv is not None else None)

    explicit_targets = sum(
        flag is not None for flag in (ns.page, ns.image, ns.firmware_mode)
    )
    if explicit_targets > 1:
        parser.error("Cannot combine --page, --image, and --firmware-mode; choose one target mode.")

    if ns.preview_only and ns.firmware_mode is not None:
        parser.error("--preview-only cannot be used with --firmware-mode (firmware modes require BLE hardware).")

    try:
        cfg = load_config(ns.config_path)
    except ConfigError as exc:
        parser.error(str(exc))

    device_name = ns.device or cfg.device or DEFAULT_DEVICE_NAME
    provider_timeout_seconds = ns.timeout if ns.timeout is not None else cfg.timeout
    timeout_seconds = (
        provider_timeout_seconds
        if provider_timeout_seconds is not None
        else DEFAULT_TIMEOUT_SECONDS
    )
    battery = ns.battery if ns.battery is not None else cfg.battery
    agy_bin = ns.agy_bin if ns.agy_bin is not None else cfg.agy_bin
    codex_bin = ns.codex_bin if ns.codex_bin is not None else cfg.codex_bin
    page_name = ns.page or cfg.default_page or DEFAULT_PAGE_NAME

    if_changed = (
        ns.if_changed
        if ns.if_changed is not None
        else (cfg.if_changed if cfg.if_changed is not None else False)
    )
    min_delta = (
        ns.min_delta
        if ns.min_delta is not None
        else (cfg.min_delta if cfg.min_delta is not None else DEFAULT_MIN_DELTA_PCT)
    )
    min_delta_dollars = (
        ns.min_delta_dollars
        if ns.min_delta_dollars is not None
        else (cfg.min_delta_dollars if cfg.min_delta_dollars is not None else DEFAULT_MIN_DELTA_DOLLARS)
    )
    max_age = (
        ns.max_age
        if ns.max_age is not None
        else (cfg.max_age if cfg.max_age is not None else DEFAULT_MAX_AGE_SECONDS)
    )
    refresh_policy = RefreshPolicy(
        min_delta_pct=min_delta,
        max_stale_seconds=max_age,
        min_delta_cents=round(min_delta_dollars * 100),
    )

    if ns.image is not None:
        target = StaticImageTarget(
            image_path=ns.image,
            dither=not ns.no_dither,
            fit=ImageFit(ns.fit),
            contrast=ns.contrast,
        )
    elif ns.firmware_mode is not None:
        mode = (
            FirmwareDisplayMode.CALENDAR
            if ns.firmware_mode == "calendar"
            else FirmwareDisplayMode.CLOCK
        )
        target = FirmwareModeTarget(mode=mode)
    else:
        target = DynamicPageTarget(
            page_name=page_name,
            battery=battery,
            agy_bin=agy_bin,
            codex_bin=codex_bin,
        )

    preview_path = ns.preview_path
    if ns.preview_only and not preview_path:
        preview_path = "preview.png"

    return CliOptions(
        target=target,
        device_name=device_name,
        preview_path=preview_path,
        preview_only=ns.preview_only,
        config_path=ns.config_path,
        timeout_seconds=timeout_seconds,
        provider_timeout_seconds=provider_timeout_seconds,
        list_pages=ns.list_pages,
        if_changed=if_changed,
        force=ns.force,
        refresh_policy=refresh_policy,
        state_file=ns.state_file,
    )


def write_preview_png(png_bytes: bytes, path: str) -> Path:
    dest = Path(path).expanduser()
    if dest.parent and str(dest.parent) != ".":
        dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(png_bytes)
    return dest


def _print_pages() -> None:
    for page in list_pages():
        alias_suffix = f" (aliases: {', '.join(page.aliases)})" if page.aliases else ""
        print(f"{page.name}{alias_suffix} - {page.description}")


def _resolve_state_path(options: CliOptions) -> Path:
    if options.state_file:
        return Path(options.state_file).expanduser()
    return default_state_path(options.device_name)


def _rendered_hash(rendered: RenderedEpdImage) -> str:
    return hashlib.sha256(rendered.bw_bytes + rendered.red_bytes).hexdigest()


def _upload_rendered(
    options: CliOptions,
    image_provider: object,
) -> int:
    try:
        asyncio.run(
            upload_image_over_ble(
                device_name=options.device_name,
                image_provider=image_provider,  # type: ignore[arg-type]
                timeout_seconds=options.timeout_seconds,
            )
        )
    except BleUploadError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"EPD updated successfully ({options.device_name}).")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    options = parse_args(argv)
    if options.list_pages:
        _print_pages()
        return 0

    target = options.target
    state_path = _resolve_state_path(options)

    if isinstance(target, FirmwareModeTarget):
        try:
            asyncio.run(
                set_firmware_mode_over_ble(
                    device_name=options.device_name,
                    mode=target.mode,
                    timeout_seconds=options.timeout_seconds,
                )
            )
        except BleUploadError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        now = datetime.now().astimezone()
        mode_name = target.mode.name.lower()
        save_refresh_state(
            state_path,
            RefreshState(
                device=options.device_name,
                target=f"firmware:{mode_name}",
                updated_at=now.timestamp(),
                date_key=now.date().isoformat(),
            ),
        )
        print(f"Switched {options.device_name} to firmware mode '{mode_name}'.")
        return 0

    if isinstance(target, StaticImageTarget):
        try:
            rendered = render_static_image(
                target.image_path,
                dither=target.dither,
                fit=target.fit,
                contrast=target.contrast,
            )
        except (OSError, ValueError) as exc:
            print(f"Error: Failed to render image {target.image_path!r}: {exc}", file=sys.stderr)
            return 1

        if options.preview_only:
            assert options.preview_path is not None
            out_path = write_preview_png(rendered.png_bytes, options.preview_path)
            print(f"Preview written to {out_path} ({len(rendered.bw_bytes)}B BW + {len(rendered.red_bytes)}B Red)")
            return 0

        now = datetime.now().astimezone()
        target_key = "image"
        content_hash = _rendered_hash(rendered)
        if options.if_changed and not options.force:
            prev = load_refresh_state(state_path)
            decision = evaluate_hash_refresh(
                prev,
                content_hash,
                now,
                options.refresh_policy,
                target=target_key,
            )
            if not decision.should_refresh:
                print(f"Skipped BLE refresh ({target_key} unchanged, reason: {decision.reason}).")
                return 0

        def _provide_static(_rssi: int | None, _ble_battery: BatteryReading | None) -> RenderedEpdImage:
            if options.preview_path:
                out_path = write_preview_png(rendered.png_bytes, options.preview_path)
                print(f"[preview] Saved {out_path}", file=sys.stderr)
            return rendered

        status = _upload_rendered(options, _provide_static)
        if status == 0:
            save_now = datetime.now().astimezone()
            save_refresh_state(
                state_path,
                RefreshState(
                    device=options.device_name,
                    target=target_key,
                    updated_at=save_now.timestamp(),
                    date_key=save_now.date().isoformat(),
                    content_hash=content_hash,
                ),
            )
        return status

    # DynamicPageTarget
    try:
        page = resolve_page(target.page_name)
        base_ctx = PageContext(
            now=datetime.now().astimezone(),
            device_name=options.device_name,
            battery=target.battery,
            agy_bin=target.agy_bin,
            codex_bin=target.codex_bin,
            timeout_seconds=options.timeout_seconds,
            provider_timeout_seconds=options.provider_timeout_seconds,
        )
        if page.prepare_fn is not None:
            base_ctx = page.prepare_fn(base_ctx)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except QuotaFetchError as exc:
        print(f"Error: {exc}; display and state preserved.", file=sys.stderr)
        return 1

    if options.preview_only:
        rendered = page.render_fn(base_ctx)
        assert options.preview_path is not None
        out_path = write_preview_png(rendered.png_bytes, options.preview_path)
        print(f"Preview written to {out_path} ({len(rendered.bw_bytes)}B BW + {len(rendered.red_bytes)}B Red)")
        return 0

    target_key = f"page:{page.name}"
    items: list[dict[str, object]] = []
    content_hash: str | None = None
    if page.fingerprint_fn is not None:
        items = page.fingerprint_fn(base_ctx)
        if options.if_changed and not options.force:
            prev = load_refresh_state(state_path)
            decision = evaluate_quota_refresh(
                prev,
                items,
                base_ctx.now,
                options.refresh_policy,
                target=target_key,
            )
            if not decision.should_refresh:
                print(f"Skipped BLE refresh ({page.name} unchanged, reason: {decision.reason}).")
                return 0
    else:
        content_hash = _rendered_hash(page.render_fn(base_ctx))
        if options.if_changed and not options.force:
            prev = load_refresh_state(state_path)
            decision = evaluate_hash_refresh(
                prev,
                content_hash,
                base_ctx.now,
                options.refresh_policy,
                target=target_key,
            )
            if not decision.should_refresh:
                print(f"Skipped BLE refresh ({page.name} unchanged, reason: {decision.reason}).")
                return 0

    def _provide_dynamic(rssi: int | None, ble_battery: BatteryReading | None) -> RenderedEpdImage:
        render_ctx = replace(
            base_ctx,
            now=datetime.now().astimezone(),
            rssi=rssi,
            battery=ble_battery or base_ctx.battery,
        )
        rendered = page.render_fn(render_ctx)
        if options.preview_path:
            out_path = write_preview_png(rendered.png_bytes, options.preview_path)
            print(f"[preview] Saved {out_path}", file=sys.stderr)
        return rendered

    status = _upload_rendered(options, _provide_dynamic)
    if status == 0:
        save_now = datetime.now().astimezone()
        save_refresh_state(
            state_path,
            RefreshState(
                device=options.device_name,
                target=target_key,
                updated_at=save_now.timestamp(),
                date_key=save_now.date().isoformat(),
                items=items,
                content_hash=content_hash,
            ),
        )
    return status


if __name__ == "__main__":
    raise SystemExit(main())
