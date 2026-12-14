"""Behavior tests for epd-ai-quota."""

from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import time
import urllib.error
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from PIL import Image

from epd_ai_quota.ble import BleUploadError, build_set_time_packet, build_write_image_packets, parse_init_notification
from epd_ai_quota.cli import main, parse_args
from epd_ai_quota.config import ConfigError, load_config
from epd_ai_quota.cursor import (
    count_remaining_workdays,
    default_cursor_cli_auth_path,
    default_cursor_state_db_path,
    fetch_cursor,
    format_cents_as_dollars,
    load_cursor_cli_credentials,
    load_cursor_credentials,
    local_day_window_ms,
    parse_cursor_filtered_usage_page_json,
    parse_cursor_me_json,
    parse_cursor_period_usage_json,
    parse_cursor_team_spend_json,
    parse_cursor_teams_json,
    parse_cursor_today_spend_cents,
)
from epd_ai_quota.fetcher import (
    DEFAULT_AGY_TIMEOUT_SECONDS,
    DEFAULT_CODEX_TIMEOUT_SECONDS,
    QuotaFetchError,
    fetch_all_sections,
    fetch_antigravity,
    fetch_codex,
    fetch_work_sections,
    format_reset_date,
    parse_antigravity_usage_json,
    parse_codex_rate_limits_result,
)
from epd_ai_quota.gemini import (
    GeminiDailyBaseline,
    _active_window_overlap_seconds,
    build_gemini_daily_row,
    compute_gemini_daily_share,
    default_gemini_baseline_path,
    format_quota_pct,
    load_gemini_baseline,
    reconcile_gemini_baseline,
    save_gemini_baseline,
)
from epd_ai_quota.imaging import COLOR_BLACK, COLOR_RED, COLOR_WHITE, render_static_image
from epd_ai_quota.lunar import format_lunar_date
from epd_ai_quota.models import (
    BadgeStyle,
    BatteryReading,
    DashboardSnapshot,
    DynamicPageTarget,
    EpdProtocol,
    FetchStatus,
    FirmwareDisplayMode,
    FirmwareModeTarget,
    ImageFit,
    ProviderFailure,
    QuotaFetchResult,
    QuotaRow,
    QuotaSection,
    RefreshPolicy,
    RefreshState,
    StaticImageTarget,
)
from epd_ai_quota.pages import PageContext, list_pages, resolve_page
from epd_ai_quota.pages.quota import (
    QuotaRenderer,
    _compute_card_layout,
    format_header_right_text,
    quota_fingerprint,
)
from epd_ai_quota.pages.work import render_work_page, work_fingerprint
from epd_ai_quota.state import (
    default_state_path,
    evaluate_hash_refresh,
    evaluate_quota_refresh,
    load_refresh_state,
    save_refresh_state,
    write_json_atomic,
)


def test_lunar_date_conversion() -> None:
    assert format_lunar_date(date(2026, 12, 1)) == "十月廿三"
    assert format_lunar_date(date(2026, 1, 1)) == "冬月十三"
    assert format_lunar_date(date(2026, 2, 17)) == "正月初一"
    assert format_lunar_date(date(2025, 7, 25)) == "闰六月初一"
    assert format_lunar_date(date(2025, 8, 23)) == "七月初一"


def test_format_reset_date_variants() -> None:
    tz = timezone(timedelta(hours=8))
    now = datetime(2026, 12, 1, 22, 34, 0, tzinfo=tz)

    assert format_reset_date("1970-01-01T00:00:00Z", now=now) == "满额未用"
    assert format_reset_date(0, now=now) == "满额未用"
    assert format_reset_date("2026-12-01T14:00:00Z", now=now) == "即将重置"

    # Same day: 23:45 CST = 15:45 UTC (1h11m later)
    assert format_reset_date("2026-12-01T15:45:00Z", now=now) == "1h11m后 (今天 23:45)"
    # Tomorrow: 00:05 CST = 16:05 UTC (1h31m later)
    assert format_reset_date("2026-12-01T16:05:00Z", now=now) == "1h31m后 (明天 00:05)"
    # Multi-day: 12-08 14:05 CST = 06:05 UTC (6d15h later)
    assert format_reset_date("2026-12-08T06:05:00Z", now=now) == "6d15h后 (12-08 14:05)"


def test_antigravity_usage_parser() -> None:
    payload = json.dumps({
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {
                                "id": "gemini-weekly",
                                "window": "weekly",
                                "remaining_fraction": 0.9407444,
                                "reset_time": "2026-12-08T06:05:00Z",
                            },
                            {
                                "id": "gemini-5h",
                                "window": "5h",
                                "remaining_fraction": 0.9114226,
                                "reset_time": "2026-12-01T16:05:00Z",
                            },
                        ],
                    },
                    {
                        "name": "Claude and GPT models (3P Orch)",
                        "buckets": [
                            {
                                "id": "3p-weekly",
                                "window": "weekly",
                                "remaining_fraction": 0.9589862,
                                "reset_time": "2026-12-06T04:07:00Z",
                            },
                            {
                                "id": "3p-5h",
                                "window": "5h",
                                "remaining_fraction": 1,
                                "reset_time": "1970-01-01T00:00:00Z",
                            },
                        ],
                    },
                ]
            },
        },
    })

    tz = timezone(timedelta(hours=8))
    now = datetime(2026, 12, 1, 22, 34, 0, tzinfo=tz)
    sections = parse_antigravity_usage_json(payload, now=now)

    assert len(sections) == 2
    assert sections[0].title == "Gemini Models"
    assert sections[1].title == "Claude & GPT"
    for section in sections:
        assert "Orch" not in section.title
        assert "3P" not in section.title
        assert section.badge == "AGY"
        assert section.badge_style == BadgeStyle.BLACK

    assert sections[0].rows[0].label == "5小时"
    assert sections[0].rows[0].remaining_percent == 91
    assert sections[0].rows[0].reset_text == "1h31m后 (明天 00:05)"
    assert sections[0].rows[1].label == "周配额"
    assert sections[0].rows[1].remaining_percent == 94
    assert sections[0].rows[1].reset_text == "6d15h后 (12-08 14:05)"

    assert sections[1].rows[0].label == "5小时"
    assert sections[1].rows[0].remaining_percent == 100
    assert sections[1].rows[0].reset_text == "满额未用"
    assert sections[1].rows[1].label == "周配额"
    assert sections[1].rows[1].remaining_percent == 96
    assert sections[1].rows[1].reset_text == "4d13h后 (12-06 12:07)"


def test_codex_rate_limits_parser() -> None:
    tz = timezone(timedelta(hours=8))
    now = datetime(2026, 12, 1, 23, 27, 0, tzinfo=tz)
    resets_at = int((now + timedelta(days=4, hours=13)).timestamp())

    payload = json.dumps({
        "id": 2,
        "result": {
            "rateLimits": {
                "limitId": "codex",
                "primary": {
                    "usedPercent": 17,
                    "windowDurationMins": 10080,
                    "resetsAt": resets_at,
                },
                "secondary": None,
                "planType": "plus",
            }
        },
    })

    section = parse_codex_rate_limits_result(payload, now=now)
    assert section.title == "Codex (Plus)"
    assert section.badge == "GPT"
    assert section.badge_style == BadgeStyle.RED
    assert len(section.rows) == 1
    assert section.rows[0].label == "周配额"
    assert section.rows[0].remaining_percent == 83
    assert section.rows[0].reset_text == "4d13h后 (12-06 12:27)"

    with pytest.raises(QuotaFetchError):
        parse_codex_rate_limits_result('{"id": 2, "error": {"message": "not signed in"}}')


def test_ble_packet_headers_and_init_notification() -> None:
    bw = bytes([0xAA] * 25)
    red = bytes([0x55] * 25)

    v19 = build_write_image_packets(bw=bw, red=red, chunk_size=18, protocol=EpdProtocol.LEGACY_V19)
    assert len(v19) == 4
    assert (v19[0][0], v19[0][1]) == (0x30, 0x0F)
    assert (v19[1][0], v19[1][1]) == (0x30, 0xFF)
    assert (v19[2][0], v19[2][1]) == (0x30, 0x00)
    assert (v19[3][0], v19[3][1]) == (0x30, 0xF0)

    v1a = build_write_image_packets(bw=bw, red=red, chunk_size=18, protocol=EpdProtocol.RLE_V1A)
    assert len(v1a) == 4
    assert (v1a[0][0], v1a[0][1]) == (0x30, 0x02)
    assert (v1a[1][0], v1a[1][1]) == (0x30, 0x00)
    assert (v1a[2][0], v1a[2][1]) == (0x30, 0x03)
    assert (v1a[3][0], v1a[3][1]) == (0x30, 0x01)

    assert parse_init_notification("mtu=244") == (244, EpdProtocol.LEGACY_V19)
    assert parse_init_notification("mtu=244 rle=1") == (244, EpdProtocol.RLE_V1A)
    assert parse_init_notification("invalid") is None


@pytest.mark.parametrize("battery_raw", [None, "2.9V"])
def test_renderer_outputs_strict_bwr_bitmaps_and_png(battery_raw: str | None) -> None:
    tz = timezone(timedelta(hours=8))
    snapshot = DashboardSnapshot(
        generated_at=datetime(2026, 12, 1, 22, 55, 0, tzinfo=tz),
        sections=(
            QuotaSection(
                title="Gemini Models",
                badge="AGY",
                badge_style=BadgeStyle.BLACK,
                rows=(
                    QuotaRow(label="5小时", remaining_percent=91, reset_text="1h31m后 (明天 00:05)"),
                    QuotaRow(label="周配额", remaining_percent=94, reset_text="6d15h后 (12-08 14:05)"),
                ),
            ),
            QuotaSection(
                title="Claude & GPT",
                badge="AGY",
                badge_style=BadgeStyle.BLACK,
                rows=(
                    QuotaRow(label="5小时", remaining_percent=100, reset_text="满额未用"),
                    QuotaRow(label="周配额", remaining_percent=18, reset_text="4d13h后 (12-06 12:07)"),
                ),
            ),
            QuotaSection(
                title="Codex (Plus)",
                badge="GPT",
                badge_style=BadgeStyle.RED,
                rows=(
                    QuotaRow(label="周配额", remaining_percent=83, reset_text="4d13h后 (12-06 12:27)"),
                ),
            ),
        ),
        battery=BatteryReading.parse(battery_raw) if battery_raw else None,
        device_name="NRF_EPD_7836",
        rssi=-58,
    )

    rendered = QuotaRenderer().render(snapshot)
    assert rendered.width == 400
    assert rendered.height == 300
    assert len(rendered.bw_bytes) == 15_000
    assert len(rendered.red_bytes) == 15_000
    assert rendered.png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    assert any(b != 0xFF for b in rendered.bw_bytes)
    assert any(b != 0xFF for b in rendered.red_bytes)

    img = Image.open(io.BytesIO(rendered.png_bytes)).convert("RGB")
    assert img.size == (400, 300)
    color_counts = img.getcolors(maxcolors=16)
    assert color_counts is not None
    colors = {color for _, color in color_counts}
    assert colors == {COLOR_BLACK, COLOR_WHITE, COLOR_RED}


def test_format_header_right_text() -> None:
    tz = timezone(timedelta(hours=8))
    assert format_header_right_text(datetime(2026, 12, 1, 22, 55, 0, tzinfo=tz)) == "十月廿三 更新于22:55"
    assert format_header_right_text(datetime(2025, 7, 25, 8, 5, 0, tzinfo=tz)) == "闰六月初一 更新于08:05"


@pytest.mark.parametrize("battery_raw", ["95%", "2.9V"])
def test_renderer_long_lunar_date_with_battery(battery_raw: str) -> None:
    tz = timezone(timedelta(hours=8))
    snapshot = DashboardSnapshot(
        generated_at=datetime(2025, 7, 25, 22, 55, 0, tzinfo=tz),
        sections=(
            QuotaSection(
                title="Gemini Models",
                badge="AGY",
                badge_style=BadgeStyle.BLACK,
                rows=(
                    QuotaRow(label="5小时", remaining_percent=91, reset_text="1h31m后 (明天 00:05)"),
                    QuotaRow(label="周配额", remaining_percent=94, reset_text="6d15h后 (12-08 14:05)"),
                ),
            ),
        ),
        battery=BatteryReading.parse(battery_raw),
        device_name="NRF_EPD_7836",
        rssi=-58,
    )

    rendered = QuotaRenderer().render(snapshot)
    assert rendered.width == 400
    assert rendered.height == 300
    assert len(rendered.bw_bytes) == 15_000
    assert len(rendered.red_bytes) == 15_000
    assert rendered.png_bytes.startswith(b"\x89PNG\r\n\x1a\n")

    img = Image.open(io.BytesIO(rendered.png_bytes)).convert("RGB")
    assert img.size == (400, 300)
    color_counts = img.getcolors(maxcolors=16)
    assert color_counts is not None
    assert {color for _, color in color_counts} == {COLOR_BLACK, COLOR_WHITE, COLOR_RED}


def test_page_registry_resolve_and_list() -> None:
    pages = list_pages()
    assert [p.name for p in pages] == ["quota", "work"]

    quota_page = resolve_page("quota")
    alias_page = resolve_page("ai-quota")
    assert quota_page is alias_page
    assert resolve_page("QUOTA") is quota_page

    work_page = resolve_page("work")
    assert resolve_page("cursor") is work_page
    assert resolve_page("work-quota") is work_page

    with pytest.raises(ValueError, match="Unknown page"):
        resolve_page("nonexistent-page")


@pytest.mark.parametrize("dither", [True, False])
@pytest.mark.parametrize("fit", [ImageFit.COVER, ImageFit.CONTAIN])
def test_render_static_image_outputs_strict_bwr_fast(
    tmp_path: Path,
    dither: bool,
    fit: ImageFit,
) -> None:
    src_path = tmp_path / "sample.png"
    # Synthetic gradient + red block + dark block with portrait aspect ratio
    src = Image.new("RGB", (300, 600), COLOR_WHITE)
    px = src.load()
    for y in range(600):
        for x in range(300):
            if y < 200:
                px[x, y] = (220, 30, 30)
            elif y < 400:
                gray = int((x / 299) * 255)
                px[x, y] = (gray, gray, gray)
            else:
                px[x, y] = (15, 25, 45)
    src.save(src_path, format="PNG")

    t0 = time.perf_counter()
    rendered = render_static_image(src_path, dither=dither, fit=fit, contrast=1.1)
    elapsed = time.perf_counter() - t0

    assert rendered.width == 400
    assert rendered.height == 300
    assert len(rendered.bw_bytes) == 15_000
    assert len(rendered.red_bytes) == 15_000
    assert rendered.png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    assert elapsed < 3.0

    img = Image.open(io.BytesIO(rendered.png_bytes)).convert("RGB")
    assert img.size == (400, 300)
    color_counts = img.getcolors(maxcolors=16)
    assert color_counts is not None
    colors = {color for _, color in color_counts}
    assert colors <= {COLOR_BLACK, COLOR_WHITE, COLOR_RED}
    assert COLOR_RED in colors
    assert COLOR_BLACK in colors
    assert COLOR_WHITE in colors


def test_build_set_time_packet_positive_and_negative_tz() -> None:
    dt_pos = datetime(2026, 12, 1, 22, 30, 0, tzinfo=timezone(timedelta(hours=8)))
    pkt_cal = build_set_time_packet(dt_pos, FirmwareDisplayMode.CALENDAR)
    assert len(pkt_cal) == 7
    cmd, ts, tz_h, mode = struct.unpack(">BIbB", pkt_cal)
    assert cmd == 0x20
    assert ts == int(dt_pos.timestamp())
    assert tz_h == 8
    assert mode == 1

    dt_neg = datetime(2026, 12, 1, 9, 30, 0, tzinfo=timezone(timedelta(hours=-5)))
    pkt_clk = build_set_time_packet(dt_neg, FirmwareDisplayMode.CLOCK)
    assert len(pkt_clk) == 7
    cmd, ts, tz_h, mode = struct.unpack(">BIbB", pkt_clk)
    assert cmd == 0x20
    assert ts == int(dt_neg.timestamp())
    assert tz_h == -5
    assert mode == 2


def test_config_loading_and_cli_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    # Missing default config returns empty AppConfig
    empty_cfg = load_config()
    assert empty_cfg.device is None

    # Missing explicit config raises ConfigError
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "missing.toml")

    cfg_file = tmp_path / "epd.toml"
    cfg_file.write_text(
        '\n'.join([
            'device = "NRF_EPD_WORK"',
            'default_page = "ai-quota"',
            "timeout = 45",
            'agy_bin = "/opt/bin/agy"',
            'codex_bin = "/opt/bin/codex"',
            'battery = "88%"',
        ]),
        encoding="utf-8",
    )

    opts = parse_args(["--config", str(cfg_file), "--preview-only"])
    assert opts.device_name == "NRF_EPD_WORK"
    assert opts.timeout_seconds == 45
    assert opts.provider_timeout_seconds == 45
    assert isinstance(opts.target, DynamicPageTarget)
    assert opts.target.page_name == "ai-quota"
    assert opts.target.agy_bin == "/opt/bin/agy"
    assert opts.target.codex_bin == "/opt/bin/codex"
    assert opts.target.battery is not None
    assert opts.target.battery.display_text == "88%"

    # CLI flags override config values
    override = parse_args([
        "--config", str(cfg_file),
        "--device", "NRF_EPD_HOME",
        "--page", "quota",
        "--timeout", "15",
        "--battery", "3.0V",
    ])
    assert override.device_name == "NRF_EPD_HOME"
    assert override.timeout_seconds == 15
    assert override.provider_timeout_seconds == 15
    assert isinstance(override.target, DynamicPageTarget)
    assert override.target.page_name == "quota"
    assert override.target.battery is not None
    assert override.target.battery.display_text == "3.0V"


def test_cli_targets_and_validation(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    img_opts = parse_args([
        "--image", "/tmp/pic.png",
        "--no-dither",
        "--fit", "contain",
        "--contrast", "1.3",
        "--preview-only",
    ])
    assert isinstance(img_opts.target, StaticImageTarget)
    assert img_opts.target.image_path == "/tmp/pic.png"
    assert img_opts.target.dither is False
    assert img_opts.target.fit == ImageFit.CONTAIN
    assert img_opts.target.contrast == pytest.approx(1.3)

    fw_opts = parse_args(["--firmware-mode", "clock"])
    assert isinstance(fw_opts.target, FirmwareModeTarget)
    assert fw_opts.target.mode == FirmwareDisplayMode.CLOCK

    with pytest.raises(SystemExit):
        parse_args(["--image", "/tmp/pic.png", "--firmware-mode", "calendar"])

    with pytest.raises(SystemExit):
        parse_args(["--page", "quota", "--image", "/tmp/pic.png"])

    with pytest.raises(SystemExit):
        parse_args(["--firmware-mode", "calendar", "--preview-only"])

    assert main(["--list-pages"]) == 0
    captured = capsys.readouterr()
    assert "quota" in captured.out
    assert "ai-quota" in captured.out


def test_cli_parse_args_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    opts = parse_args(["--preview-only"])
    assert opts.device_name == "NRF_EPD_7836"
    assert opts.preview_only is True
    assert opts.preview_path == "preview.png"
    assert opts.timeout_seconds == 30
    assert opts.provider_timeout_seconds is None
    assert opts.if_changed is False
    assert opts.force is False
    assert RefreshPolicy() == RefreshPolicy(min_delta_pct=3, max_stale_seconds=0)
    assert opts.refresh_policy == RefreshPolicy(min_delta_pct=3, max_stale_seconds=0)
    assert opts.state_file is None
    assert isinstance(opts.target, DynamicPageTarget)
    assert opts.target.page_name == "quota"


def test_state_persistence_and_default_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    resolved = default_state_path("NRF/EPD: 7836")
    assert resolved == tmp_path / ".cache" / "epd-ai-quota" / "NRF_EPD_7836.json"

    assert load_refresh_state(resolved) is None

    resolved.parent.mkdir(parents=True, exist_ok=True)
    resolved.write_text("{not valid json", encoding="utf-8")
    assert load_refresh_state(resolved) is None

    resolved.write_text(json.dumps({"device": "NRF_EPD_7836", "target": "page:quota"}), encoding="utf-8")
    assert load_refresh_state(resolved) is None

    state = RefreshState(
        device="NRF_EPD_7836",
        target="page:quota",
        updated_at=1796128200.0,
        date_key="2026-12-01",
        items=[{"title": "Gemini Models", "label": "5小时", "remaining_percent": 91}],
        content_hash=None,
    )
    save_refresh_state(resolved, state)

    leftover_tmps = list(resolved.parent.glob("*.tmp"))
    assert leftover_tmps == []
    loaded = load_refresh_state(resolved)
    assert loaded == state


def test_evaluate_quota_refresh_rules() -> None:
    tz = timezone(timedelta(hours=8))
    base_now = datetime(2026, 12, 1, 14, 0, 0, tzinfo=tz)
    policy = RefreshPolicy(min_delta_pct=3, max_stale_seconds=3600)
    base_items: list[dict[str, object]] = [
        {"title": "Gemini Models", "label": "5小时", "remaining_percent": 80},
        {"title": "Codex (Plus)", "label": "周配额", "remaining_percent": 31},
    ]

    # Initial run
    assert evaluate_quota_refresh(None, base_items, base_now, policy).reason == "initial"
    assert evaluate_quota_refresh(None, base_items, base_now, policy).should_refresh is True

    prev = RefreshState(
        device="NRF_EPD_7836",
        target="page:quota",
        updated_at=base_now.timestamp(),
        date_key=base_now.date().isoformat(),
        items=base_items,
    )

    # Small drop or +1% rolling-window jitter (< 3%) same day within max-age -> skips
    ten_min_later = base_now + timedelta(minutes=10)
    small_drop: list[dict[str, object]] = [
        {"title": "Gemini Models", "label": "5小时", "remaining_percent": 78},
        {"title": "Codex (Plus)", "label": "周配额", "remaining_percent": 31},
    ]
    decision_skip = evaluate_quota_refresh(prev, small_drop, ten_min_later, policy)
    assert decision_skip.should_refresh is False
    assert decision_skip.reason == "unchanged"

    small_jitter_up: list[dict[str, object]] = [
        {"title": "Gemini Models", "label": "5小时", "remaining_percent": 81},
        {"title": "Codex (Plus)", "label": "周配额", "remaining_percent": 31},
    ]
    decision_jitter = evaluate_quota_refresh(prev, small_jitter_up, ten_min_later, policy)
    assert decision_jitter.should_refresh is False
    assert decision_jitter.reason == "unchanged"

    # Drop >= 3% -> refreshes ("delta")
    big_drop: list[dict[str, object]] = [
        {"title": "Gemini Models", "label": "5小时", "remaining_percent": 77},
        {"title": "Codex (Plus)", "label": "周配额", "remaining_percent": 31},
    ]
    decision_delta = evaluate_quota_refresh(prev, big_drop, ten_min_later, policy)
    assert decision_delta.should_refresh is True
    assert decision_delta.reason == "delta"

    # Quota increase (reset, e.g. 40% -> 100%) -> refreshes ("quota-reset")
    prev_low = RefreshState(
        device="NRF_EPD_7836",
        target="page:quota",
        updated_at=base_now.timestamp(),
        date_key=base_now.date().isoformat(),
        items=[{"title": "Gemini Models", "label": "5小时", "remaining_percent": 40}],
    )
    reset_items: list[dict[str, object]] = [
        {"title": "Gemini Models", "label": "5小时", "remaining_percent": 100},
    ]
    decision_reset = evaluate_quota_refresh(prev_low, reset_items, ten_min_later, policy)
    assert decision_reset.should_refresh is True
    assert decision_reset.reason == "quota-reset"

    # Crossing 30% low threshold (31% -> 29%, delta 2% < 3%) -> refreshes ("threshold-crossed")
    cross_items: list[dict[str, object]] = [
        {"title": "Gemini Models", "label": "5小时", "remaining_percent": 80},
        {"title": "Codex (Plus)", "label": "周配额", "remaining_percent": 29},
    ]
    decision_cross = evaluate_quota_refresh(prev, cross_items, ten_min_later, policy)
    assert decision_cross.should_refresh is True
    assert decision_cross.reason == "threshold-crossed"

    # Day rollover -> refreshes ("new-day")
    next_day = base_now + timedelta(days=1)
    decision_day = evaluate_quota_refresh(prev, base_items, next_day, policy)
    assert decision_day.should_refresh is True
    assert decision_day.reason == "new-day"

    # max_stale_seconds elapsed -> refreshes ("max-age")
    stale_time = base_now + timedelta(seconds=3600)
    decision_age = evaluate_quota_refresh(prev, base_items, stale_time, policy)
    assert decision_age.should_refresh is True
    assert decision_age.reason == "max-age"

    # max_stale_seconds == 0 disables max-age heartbeat
    no_age_policy = RefreshPolicy(min_delta_pct=3, max_stale_seconds=0)
    assert evaluate_quota_refresh(prev, base_items, stale_time, no_age_policy).should_refresh is False

    # Structure change -> refreshes ("structure-changed")
    renamed_items: list[dict[str, object]] = [
        {"title": "Gemini Models", "label": "5小时", "remaining_percent": 80},
    ]
    decision_struct = evaluate_quota_refresh(prev, renamed_items, ten_min_later, policy)
    assert decision_struct.should_refresh is True
    assert decision_struct.reason == "structure-changed"

    # Target switch (firmware:calendar -> page:quota) -> refreshes ("target-changed")
    prev_fw = RefreshState(
        device="NRF_EPD_7836",
        target="firmware:calendar",
        updated_at=base_now.timestamp(),
        date_key=base_now.date().isoformat(),
    )
    decision_target = evaluate_quota_refresh(prev_fw, base_items, ten_min_later, policy)
    assert decision_target.should_refresh is True
    assert decision_target.reason == "target-changed"


def test_evaluate_hash_refresh_for_static_images() -> None:
    tz = timezone(timedelta(hours=8))
    now = datetime(2026, 12, 1, 14, 0, 0, tzinfo=tz)
    policy = RefreshPolicy(min_delta_pct=3, max_stale_seconds=60)

    assert evaluate_hash_refresh(None, "abc123", now, policy) == evaluate_hash_refresh(None, "abc123", now, policy)
    assert evaluate_hash_refresh(None, "abc123", now, policy).reason == "initial"

    prev = RefreshState(
        device="NRF_EPD_7836",
        target="image",
        updated_at=(now - timedelta(days=5)).timestamp(),
        date_key="2026-11-26",
        content_hash="abc123",
    )
    # Static wallpaper should not re-flash due to age or day rollover when hash matches
    same = evaluate_hash_refresh(prev, "abc123", now, policy)
    assert same.should_refresh is False
    assert same.reason == "unchanged"

    changed = evaluate_hash_refresh(prev, "def456", now, policy)
    assert changed.should_refresh is True
    assert changed.reason == "content-changed"

    prev_quota = RefreshState(
        device="NRF_EPD_7836",
        target="page:quota",
        updated_at=now.timestamp(),
        date_key=now.date().isoformat(),
    )
    switched = evaluate_hash_refresh(prev_quota, "abc123", now, policy)
    assert switched.should_refresh is True
    assert switched.reason == "target-changed"


def test_config_and_cli_refresh_policy_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    cfg_file = tmp_path / "refresh.toml"
    cfg_file.write_text(
        "\n".join([
            "if_changed = true",
            "min_delta = 5",
            "max_age = 0",
        ]),
        encoding="utf-8",
    )
    opts = parse_args(["--config", str(cfg_file)])
    assert opts.if_changed is True
    assert opts.refresh_policy == RefreshPolicy(min_delta_pct=5, max_stale_seconds=0)

    override = parse_args([
        "--config", str(cfg_file),
        "--no-if-changed",
        "--force",
        "--min-delta", "2",
        "--max-age", "900",
        "--state-file", str(tmp_path / "custom.json"),
    ])
    assert override.if_changed is False
    assert override.force is True
    assert override.refresh_policy == RefreshPolicy(min_delta_pct=2, max_stale_seconds=900)
    assert override.state_file == str(tmp_path / "custom.json")

    bad_cfg = tmp_path / "bad.toml"
    bad_cfg.write_text("min_delta = true\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="min_delta"):
        load_config(bad_cfg)

    bad_cfg2 = tmp_path / "bad2.toml"
    bad_cfg2.write_text('if_changed = "yes"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="if_changed"):
        load_config(bad_cfg2)


def test_cli_if_changed_end_to_end_quota_and_ble_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_file = tmp_path / "device-state.json"
    preview_file = tmp_path / "preview.png"

    current_pct = {"gemini": 90}

    def fake_fetch_all_sections(**kwargs: object) -> QuotaFetchResult:
        del kwargs
        return QuotaFetchResult(
            sections=(
                QuotaSection(
                    title="Gemini Models",
                    badge="AGY",
                    badge_style=BadgeStyle.BLACK,
                    rows=(
                        QuotaRow(label="5小时", remaining_percent=current_pct["gemini"], reset_text="1h后"),
                    ),
                ),
            ),
            failures=(),
        )

    ble_calls: list[str] = []
    ble_should_fail = {"fail": False}

    async def fake_upload_image_over_ble(
        *,
        device_name: str,
        image_provider: object,
        timeout_seconds: int = 30,
    ) -> None:
        del timeout_seconds
        ble_calls.append(device_name)
        if ble_should_fail["fail"]:
            raise BleUploadError("device not found")
        provider = image_provider  # type: ignore[assignment]
        rendered = provider(-55, BatteryReading.from_percent(92))
        assert len(rendered.bw_bytes) == 15_000

    async def fake_set_firmware_mode_over_ble(
        *,
        device_name: str,
        mode: FirmwareDisplayMode,
        timeout_seconds: int = 30,
    ) -> None:
        del timeout_seconds
        ble_calls.append(f"{device_name}:fw:{mode.name.lower()}")

    monkeypatch.setattr("epd_ai_quota.pages.quota.fetch_all_sections", fake_fetch_all_sections)
    monkeypatch.setattr("epd_ai_quota.cli.upload_image_over_ble", fake_upload_image_over_ble)
    monkeypatch.setattr("epd_ai_quota.cli.set_firmware_mode_over_ble", fake_set_firmware_mode_over_ble)

    # 1. --preview-only --if-changed must NOT call BLE or create state file
    assert main(["--page", "quota", "--if-changed", "--preview-only", "--preview", str(preview_file), "--state-file", str(state_file)]) == 0
    assert ble_calls == []
    assert not state_file.exists()
    assert preview_file.is_file()

    # 2. Failed BLE upload must NOT write state file
    ble_should_fail["fail"] = True
    assert main(["--page", "quota", "--if-changed", "--state-file", str(state_file)]) == 1
    assert len(ble_calls) == 1
    assert not state_file.exists()

    # 3. Successful initial --if-changed upload saves state file
    ble_should_fail["fail"] = False
    assert main(["--page", "quota", "--if-changed", "--state-file", str(state_file)]) == 0
    assert len(ble_calls) == 2
    saved = load_refresh_state(state_file)
    assert saved is not None
    assert saved.target == "page:quota"
    assert saved.items[0]["remaining_percent"] == 90

    # 4. Small drop (90 -> 88, delta=2 < 3) skips BLE completely
    current_pct["gemini"] = 88
    capsys.readouterr()
    assert main(["--page", "quota", "--if-changed", "--state-file", str(state_file)]) == 0
    out = capsys.readouterr().out
    assert "Skipped BLE refresh" in out
    assert len(ble_calls) == 2  # unchanged!

    # 5. Failed BLE upload when change occurs preserves prior state file
    current_pct["gemini"] = 80
    ble_should_fail["fail"] = True
    assert main(["--page", "quota", "--if-changed", "--state-file", str(state_file)]) == 1
    assert len(ble_calls) == 3
    preserved = load_refresh_state(state_file)
    assert preserved is not None
    assert preserved.items[0]["remaining_percent"] == 90

    # 6. Successful upload updates state file to new percentage
    ble_should_fail["fail"] = False
    assert main(["--page", "quota", "--if-changed", "--state-file", str(state_file)]) == 0
    assert len(ble_calls) == 4
    updated = load_refresh_state(state_file)
    assert updated is not None
    assert updated.items[0]["remaining_percent"] == 80

    # 7. --force overrides --if-changed even when unchanged
    assert main(["--page", "quota", "--if-changed", "--force", "--state-file", str(state_file)]) == 0
    assert len(ble_calls) == 5

    # 8. Switching to firmware calendar writes target="firmware:calendar", so next --page quota --if-changed refreshes
    assert main(["--firmware-mode", "calendar", "--state-file", str(state_file)]) == 0
    assert len(ble_calls) == 6
    fw_state = load_refresh_state(state_file)
    assert fw_state is not None
    assert fw_state.target == "firmware:calendar"

    assert main(["--page", "quota", "--if-changed", "--state-file", str(state_file)]) == 0
    assert len(ble_calls) == 7
    restored = load_refresh_state(state_file)
    assert restored is not None
    assert restored.target == "page:quota"


def test_cli_if_changed_static_image(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    state_file = tmp_path / "img-state.json"
    img_path = tmp_path / "wall.png"
    Image.new("RGB", (400, 300), COLOR_WHITE).save(img_path, format="PNG")

    ble_calls: list[str] = []

    async def fake_upload_image_over_ble(
        *,
        device_name: str,
        image_provider: object,
        timeout_seconds: int = 30,
    ) -> None:
        ble_calls.append(device_name)
        provider = image_provider  # type: ignore[assignment]
        provider(None, None)

    monkeypatch.setattr("epd_ai_quota.cli.upload_image_over_ble", fake_upload_image_over_ble)

    assert main(["--image", str(img_path), "--if-changed", "--state-file", str(state_file)]) == 0
    assert len(ble_calls) == 1

    capsys.readouterr()
    assert main(["--image", str(img_path), "--if-changed", "--state-file", str(state_file)]) == 0
    assert "Skipped BLE refresh" in capsys.readouterr().out
    assert len(ble_calls) == 1

    # Modify image pixels -> content hash changes -> refreshes
    Image.new("RGB", (400, 300), COLOR_BLACK).save(img_path, format="PNG")
    assert main(["--image", str(img_path), "--if-changed", "--state-file", str(state_file)]) == 0
    assert len(ble_calls) == 2



def _make_agy_payload(groups: list[dict[str, object]]) -> str:
    return json.dumps({
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {"groups": groups},
        },
    })


def _make_codex_payload(
    *,
    primary: dict[str, object] | None,
    secondary: dict[str, object] | None = None,
    plan_type: str = "plus",
) -> str:
    return json.dumps({
        "id": 2,
        "result": {
            "rateLimits": {
                "limitId": "codex",
                "primary": primary,
                "secondary": secondary,
                "planType": plan_type,
            }
        },
    })


def test_antigravity_parser_rejects_malformed_and_preserves_genuine_zero() -> None:
    bad_fractions: list[object] = [None, True, False, "0.5", "bad", -0.1, 1.01, float("nan"), float("inf"), float("-inf")]
    for bad in bad_fractions:
        bucket: dict[str, object] = {"window": "5h", "reset_time": "1970-01-01T00:00:00Z"}
        if bad is not None:
            bucket["remaining_fraction"] = bad
        payload = _make_agy_payload([{"name": "Gemini Models", "buckets": [bucket]}])
        with pytest.raises(QuotaFetchError):
            parse_antigravity_usage_json(payload)

    # Empty groups or group with 0 valid rows must fail closed
    with pytest.raises(QuotaFetchError):
        parse_antigravity_usage_json(_make_agy_payload([]))
    with pytest.raises(QuotaFetchError):
        parse_antigravity_usage_json(_make_agy_payload([{"name": "Gemini Models", "buckets": []}]))

    # Genuine 0 and 0.0 must remain valid 0%
    for zero_val in (0, 0.0):
        payload = _make_agy_payload([
            {
                "name": "Gemini Models",
                "buckets": [
                    {"window": "5h", "remaining_fraction": zero_val, "reset_time": "2026-12-01T16:05:00Z"},
                ],
            }
        ])
        sections = parse_antigravity_usage_json(payload)
        assert len(sections) == 1
        assert sections[0].rows[0].remaining_percent == 0


def test_codex_parser_rejects_malformed_and_preserves_genuine_zero() -> None:
    # Legitimately absent optional window (secondary: None) is allowed
    valid = _make_codex_payload(
        primary={"usedPercent": 100, "windowDurationMins": 10080, "resetsAt": 1796531220},
        secondary=None,
    )
    section = parse_codex_rate_limits_result(valid)
    assert len(section.rows) == 1
    assert section.rows[0].remaining_percent == 0

    # Malformed supplied window usage must raise QuotaFetchError
    bad_used_values: list[object] = [None, True, False, "17", -1, 100.5, float("nan"), float("inf")]
    for bad in bad_used_values:
        primary: dict[str, object] = {"windowDurationMins": 10080}
        if bad is not None:
            primary["usedPercent"] = bad
        with pytest.raises(QuotaFetchError):
            parse_codex_rate_limits_result(_make_codex_payload(primary=primary))

    # Malformed secondary window (non-dict or bad usedPercent) must also fail
    with pytest.raises(QuotaFetchError):
        parse_codex_rate_limits_result(
            _make_codex_payload(
                primary={"usedPercent": 20, "windowDurationMins": 10080},
                secondary={"usedPercent": True, "windowDurationMins": 300},
            )
        )
    with pytest.raises(QuotaFetchError):
        parse_codex_rate_limits_result(_make_codex_payload(primary=None, secondary=None))


def test_fetch_all_sections_aggregation_and_timeouts(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    agy_sections = [
        QuotaSection(
            title="Gemini Models",
            badge="AGY",
            badge_style=BadgeStyle.BLACK,
            rows=(QuotaRow(label="5小时", remaining_percent=85, reset_text="1h后"),),
        ),
        QuotaSection(
            title="Claude & GPT",
            badge="AGY",
            badge_style=BadgeStyle.BLACK,
            rows=(QuotaRow(label="5小时", remaining_percent=90, reset_text="2h后"),),
        ),
    ]
    codex_section = QuotaSection(
        title="Codex (Plus)",
        badge="GPT",
        badge_style=BadgeStyle.RED,
        rows=(QuotaRow(label="周配额", remaining_percent=85, reset_text="4d后"),),
    )

    seen_timeouts: dict[str, int] = {}

    def fake_resolve(name: str, cli_flag: str | None = None, env_key: str | None = None) -> str:
        del cli_flag, env_key
        return f"/fake/{name}"

    def fake_agy(binary_path: str, timeout_seconds: int = DEFAULT_AGY_TIMEOUT_SECONDS) -> list[QuotaSection]:
        del binary_path
        seen_timeouts["agy"] = timeout_seconds
        return list(agy_sections)

    def fake_codex(binary_path: str, timeout_seconds: int = DEFAULT_CODEX_TIMEOUT_SECONDS) -> QuotaSection:
        del binary_path
        seen_timeouts["codex"] = timeout_seconds
        return codex_section

    monkeypatch.setattr("epd_ai_quota.fetcher.resolve_binary", fake_resolve)
    monkeypatch.setattr("epd_ai_quota.fetcher.fetch_antigravity", fake_agy)
    monkeypatch.setattr("epd_ai_quota.fetcher.fetch_codex", fake_codex)

    # Default timeouts: AGY=60, Codex=30; deterministic order AGY then Codex
    complete = fetch_all_sections()
    assert complete.status == FetchStatus.COMPLETE
    assert complete.failures == ()
    assert [s.title for s in complete.sections] == ["Gemini Models", "Claude & GPT", "Codex (Plus)"]
    assert seen_timeouts == {"agy": 60, "codex": 30}
    err_out = capsys.readouterr().err
    assert "[fetch] agy ok" in err_out
    assert "[fetch] codex ok" in err_out

    # Explicit timeout overrides both providers
    fetch_all_sections(timeout_seconds=12)
    assert seen_timeouts == {"agy": 12, "codex": 12}

    # Partial: AGY fails -> only Codex section, no fabricated 0% / 暂不可用 cards
    def fail_agy(binary_path: str, timeout_seconds: int = DEFAULT_AGY_TIMEOUT_SECONDS) -> list[QuotaSection]:
        del binary_path, timeout_seconds
        raise QuotaFetchError("agy timed out after 60s", reason="timeout")

    monkeypatch.setattr("epd_ai_quota.fetcher.fetch_antigravity", fail_agy)
    partial_agy = fetch_all_sections()
    assert partial_agy.status == FetchStatus.PARTIAL
    assert [s.title for s in partial_agy.sections] == ["Codex (Plus)"]
    assert partial_agy.failures == (
        ProviderFailure(provider="agy", reason="timeout", detail="agy timed out after 60s"),
    )
    assert all(row.label != "状态" and row.reset_text != "暂不可用" for s in partial_agy.sections for row in s.rows)

    # Partial: Codex fails -> only AGY sections
    monkeypatch.setattr("epd_ai_quota.fetcher.fetch_antigravity", fake_agy)

    def fail_codex(binary_path: str, timeout_seconds: int = DEFAULT_CODEX_TIMEOUT_SECONDS) -> QuotaSection:
        del binary_path, timeout_seconds
        raise QuotaFetchError("codex exited", reason="provider-error")

    monkeypatch.setattr("epd_ai_quota.fetcher.fetch_codex", fail_codex)
    partial_codex = fetch_all_sections()
    assert partial_codex.status == FetchStatus.PARTIAL
    assert [s.title for s in partial_codex.sections] == ["Gemini Models", "Claude & GPT"]
    assert partial_codex.failures == (
        ProviderFailure(provider="codex", reason="provider-error", detail="codex exited"),
    )

    # Total failure
    monkeypatch.setattr("epd_ai_quota.fetcher.fetch_antigravity", fail_agy)
    failed = fetch_all_sections()
    assert failed.status == FetchStatus.FAILED
    assert failed.sections == ()
    assert [f.provider for f in failed.failures] == ["agy", "codex"]


def _healthy_85_state(device: str = "NRF_EPD_7836", date_key: str | None = None) -> RefreshState:
    return RefreshState(
        device=device,
        target="page:quota",
        updated_at=datetime(2026, 12, 2, 10, 0, 0, tzinfo=timezone(timedelta(hours=8))).timestamp(),
        date_key=date_key or datetime.now().astimezone().date().isoformat(),
        items=[
            {"title": "Gemini Models", "label": "5小时", "remaining_percent": 85},
            {"title": "Claude & GPT", "label": "5小时", "remaining_percent": 85},
            {"title": "Codex (Plus)", "label": "周配额", "remaining_percent": 85},
        ],
    )


def _complete_sections(pct: int) -> tuple[QuotaSection, ...]:
    return (
        QuotaSection(
            title="Gemini Models",
            badge="AGY",
            badge_style=BadgeStyle.BLACK,
            rows=(QuotaRow(label="5小时", remaining_percent=pct, reset_text="1h后"),),
        ),
        QuotaSection(
            title="Claude & GPT",
            badge="AGY",
            badge_style=BadgeStyle.BLACK,
            rows=(QuotaRow(label="5小时", remaining_percent=pct, reset_text="2h后"),),
        ),
        QuotaSection(
            title="Codex (Plus)",
            badge="GPT",
            badge_style=BadgeStyle.RED,
            rows=(QuotaRow(label="周配额", remaining_percent=pct, reset_text="4d后"),),
        ),
    )


@pytest.mark.parametrize(
    "failure_mode",
    ["partial-agy", "partial-codex", "total"],
)
@pytest.mark.parametrize(
    "cli_flags,state_mode",
    [
        (["--if-changed"], "same-day"),
        (["--if-changed", "--force"], "same-day"),
        (["--no-if-changed"], "same-day"),
        (["--if-changed"], "new-day"),
        (["--if-changed"], "missing"),
    ],
)
def test_cli_failure_preserves_state_and_skips_ble_and_preview(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure_mode: str,
    cli_flags: list[str],
    state_mode: str,
) -> None:
    state_file = tmp_path / "state.json"
    preview_file = tmp_path / "preview.png"
    original_preview_bytes = b"ORIGINAL-PREVIEW-BYTES"
    preview_file.write_bytes(original_preview_bytes)

    original_state_bytes: bytes | None = None
    if state_mode != "missing":
        date_key = (
            (datetime.now().astimezone().date() - timedelta(days=1)).isoformat()
            if state_mode == "new-day"
            else datetime.now().astimezone().date().isoformat()
        )
        save_refresh_state(state_file, _healthy_85_state(date_key=date_key))
        original_state_bytes = state_file.read_bytes()

    sections = _complete_sections(85)

    def fake_fetch_all_sections(**kwargs: object) -> QuotaFetchResult:
        del kwargs
        if failure_mode == "partial-agy":
            return QuotaFetchResult(
                sections=(sections[2],),
                failures=(ProviderFailure("agy", "timeout", "agy timed out after 60s"),),
            )
        if failure_mode == "partial-codex":
            return QuotaFetchResult(
                sections=sections[:2],
                failures=(ProviderFailure("codex", "timeout", "codex timed out after 30s"),),
            )
        return QuotaFetchResult(
            sections=(),
            failures=(
                ProviderFailure("agy", "timeout", "agy timed out after 60s"),
                ProviderFailure("codex", "provider-error", "codex failed"),
            ),
        )

    ble_calls: list[str] = []

    async def fake_upload(**kwargs: object) -> None:
        ble_calls.append(str(kwargs.get("device_name")))

    monkeypatch.setattr("epd_ai_quota.pages.quota.fetch_all_sections", fake_fetch_all_sections)
    monkeypatch.setattr("epd_ai_quota.cli.upload_image_over_ble", fake_upload)

    rc = main(["--page", "quota", "--state-file", str(state_file), *cli_flags])
    assert rc == 1
    assert ble_calls == []
    assert "display and state preserved." in capsys.readouterr().err

    if state_mode == "missing":
        assert not state_file.exists()
    else:
        assert state_file.read_bytes() == original_state_bytes

    # --preview-only on fetch failure must also leave existing preview untouched
    rc_preview = main([
        "--page",
        "quota",
        "--preview-only",
        "--preview",
        str(preview_file),
        "--state-file",
        str(state_file),
    ])
    assert rc_preview == 1
    assert ble_calls == []
    assert preview_file.read_bytes() == original_preview_bytes


def test_cli_recovery_from_poisoned_zero_state_and_genuine_zero_transition(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_file = tmp_path / "state.json"
    poisoned_state = RefreshState(
        device="NRF_EPD_7836",
        target="page:quota",
        updated_at=datetime.now().astimezone().timestamp(),
        date_key=datetime.now().astimezone().date().isoformat(),
        items=[
            {"title": "Gemini Models", "label": "状态", "remaining_percent": 0},
            {"title": "Claude & GPT", "label": "状态", "remaining_percent": 0},
            {"title": "Codex", "label": "状态", "remaining_percent": 0},
        ],
    )
    save_refresh_state(state_file, poisoned_state)
    poisoned_bytes = state_file.read_bytes()

    current_pct = {"val": 85}
    ble_should_fail = {"fail": True}
    ble_calls: list[str] = []

    def fake_fetch_all_sections(**kwargs: object) -> QuotaFetchResult:
        del kwargs
        return QuotaFetchResult(sections=_complete_sections(current_pct["val"]), failures=())

    async def fake_upload(
        *,
        device_name: str,
        image_provider: object,
        timeout_seconds: int = 30,
    ) -> None:
        del timeout_seconds
        ble_calls.append(device_name)
        if ble_should_fail["fail"]:
            raise BleUploadError("ble down")
        provider = image_provider  # type: ignore[assignment]
        provider(-60, None)

    monkeypatch.setattr("epd_ai_quota.pages.quota.fetch_all_sections", fake_fetch_all_sections)
    monkeypatch.setattr("epd_ai_quota.cli.upload_image_over_ble", fake_upload)

    # If BLE fails during recovery, poisoned state stays until upload succeeds
    assert main(["--page", "quota", "--if-changed", "--state-file", str(state_file)]) == 1
    assert len(ble_calls) == 1
    assert state_file.read_bytes() == poisoned_bytes

    # Once BLE succeeds, poisoned state triggers structure-changed refresh and recovers to 85%
    ble_should_fail["fail"] = False
    assert main(["--page", "quota", "--if-changed", "--state-file", str(state_file)]) == 0
    assert len(ble_calls) == 2
    recovered = load_refresh_state(state_file)
    assert recovered is not None
    assert [item["remaining_percent"] for item in recovered.items] == [85, 85, 85]

    # Genuine 85% -> 0% transition (complete fetch) refreshes and saves 0%
    current_pct["val"] = 0
    assert main(["--page", "quota", "--if-changed", "--state-file", str(state_file)]) == 0
    assert len(ble_calls) == 3
    zeroed = load_refresh_state(state_file)
    assert zeroed is not None
    assert [item["remaining_percent"] for item in zeroed.items] == [0, 0, 0]


def _is_pid_alive_win32(pid: int) -> bool:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.OpenProcess(0x00101000, False, pid)
    if not handle:
        return False
    try:
        return int(kernel32.WaitForSingleObject(handle, 0)) == 0x00000102
    finally:
        kernel32.CloseHandle(handle)


def _assert_pids_terminated_win32(pids: list[int], timeout: float = 1.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if all(not _is_pid_alive_win32(pid) for pid in pids):
            return
        time.sleep(0.05)
    still_alive = [pid for pid in pids if _is_pid_alive_win32(pid)]
    assert still_alive == [], f"Expected process tree PIDs to be terminated, still alive: {still_alive}"


def _write_python_cmd_shim(tmp_path: Path, name: str, script_body: str) -> Path:
    py_script = tmp_path / f"{name}.py"
    py_script.write_text(script_body, encoding="utf-8")
    shim = tmp_path / f"{name}.cmd"
    shim.write_text(f'@echo off\r\n"{sys.executable}" "{py_script}" %*\r\n', encoding="utf-8")
    return shim


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object process-tree integration tests")
def test_windows_process_tree_timeout_kills_grandchild_and_large_stderr(tmp_path: Path) -> None:
    agy_pids = tmp_path / "agy_pids.txt"
    agy_shim = _write_python_cmd_shim(
        tmp_path,
        "agy_hang",
        f"""
import os, subprocess, sys, time
from pathlib import Path

child = subprocess.Popen(
    [sys.executable, "-c", "import sys, time; sys.stderr.write('E' * 70000); sys.stderr.flush(); time.sleep(30)"],
    stdin=subprocess.DEVNULL,
    stdout=sys.stdout,
    stderr=sys.stderr,
    close_fds=False,
)
Path({str(agy_pids)!r}).write_text(f"{{os.getpid()}}\\n{{child.pid}}\\n", encoding="utf-8")
child.wait()
""",
    )
    t0 = time.monotonic()
    with pytest.raises(QuotaFetchError) as agy_exc:
        fetch_antigravity(str(agy_shim), timeout_seconds=5)
    assert time.monotonic() - t0 < 10.0
    assert agy_exc.value.reason == "timeout"
    _assert_pids_terminated_win32([int(p) for p in agy_pids.read_text(encoding="utf-8").splitlines() if p])

    codex_pids = tmp_path / "codex_pids.txt"
    codex_shim = _write_python_cmd_shim(
        tmp_path,
        "codex_hang",
        f"""
import os, subprocess, sys, time
from pathlib import Path

child = subprocess.Popen(
    [sys.executable, "-c", "import sys, time; sys.stderr.write('X' * 80000); sys.stderr.flush(); time.sleep(30)"],
    stdin=subprocess.DEVNULL,
    stdout=sys.stdout,
    stderr=sys.stderr,
    close_fds=False,
)
Path({str(codex_pids)!r}).write_text(f"{{os.getpid()}}\\n{{child.pid}}\\n", encoding="utf-8")
child.wait()
""",
    )
    t0 = time.monotonic()
    with pytest.raises(QuotaFetchError) as codex_exc:
        fetch_codex(str(codex_shim), timeout_seconds=5)
    assert time.monotonic() - t0 < 10.0
    assert codex_exc.value.reason == "timeout"
    _assert_pids_terminated_win32([int(p) for p in codex_pids.read_text(encoding="utf-8").splitlines() if p])


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object process-tree integration tests")
def test_windows_early_exiting_wrapper_kills_grandchild(tmp_path: Path) -> None:
    # Early-exiting wrapper leaving grandchild holding stdout/stderr open and sleeping 30s
    agy_pids = tmp_path / "agy_early_pids.txt"
    agy_shim = _write_python_cmd_shim(
        tmp_path,
        "agy_early",
        f"""
import subprocess, sys
from pathlib import Path

child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(30)"],
    stdin=subprocess.DEVNULL,
    stdout=sys.stdout,
    stderr=sys.stderr,
    close_fds=False,
)
Path({str(agy_pids)!r}).write_text(str(child.pid), encoding="utf-8")
sys.exit(0)
""",
    )
    t0 = time.monotonic()
    with pytest.raises(QuotaFetchError):
        fetch_antigravity(str(agy_shim), timeout_seconds=5)
    assert time.monotonic() - t0 < 10.0
    _assert_pids_terminated_win32([int(agy_pids.read_text(encoding="utf-8").strip())])

    codex_pids = tmp_path / "codex_early_pids.txt"
    codex_shim = _write_python_cmd_shim(
        tmp_path,
        "codex_early",
        f"""
import subprocess, sys
from pathlib import Path

child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(30)"],
    stdin=subprocess.DEVNULL,
    stdout=sys.stdout,
    stderr=sys.stderr,
    close_fds=False,
)
Path({str(codex_pids)!r}).write_text(str(child.pid), encoding="utf-8")
sys.exit(0)
""",
    )
    t0 = time.monotonic()
    with pytest.raises(QuotaFetchError) as exc:
        fetch_codex(str(codex_shim), timeout_seconds=5)
    assert time.monotonic() - t0 < 10.0
    assert exc.value.reason == "timeout"
    _assert_pids_terminated_win32([int(codex_pids.read_text(encoding="utf-8").strip())])


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object process-tree integration tests")
def test_windows_codex_early_response_kills_sleeping_server_and_grandchild(tmp_path: Path) -> None:
    pids_file = tmp_path / "codex_ok_pids.txt"
    payload = _make_codex_payload(
        primary={"usedPercent": 25, "windowDurationMins": 10080, "resetsAt": 1796531220},
    )
    shim = _write_python_cmd_shim(
        tmp_path,
        "codex_ok_sleep",
        f"""
import json, os, subprocess, sys, time
from pathlib import Path

child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(30)"],
    stdin=subprocess.DEVNULL,
    stdout=sys.stdout,
    stderr=sys.stderr,
    close_fds=False,
)
Path({str(pids_file)!r}).write_text(f"{{os.getpid()}}\\n{{child.pid}}\\n", encoding="utf-8")
for raw in iter(sys.stdin.readline, ""):
    obj = json.loads(raw)
    if obj.get("id") == 2:
        sys.stdout.write({payload!r} + "\\n")
        sys.stdout.flush()
        break
time.sleep(30)
""",
    )

    t0 = time.monotonic()
    section = fetch_codex(str(shim), timeout_seconds=5)
    assert time.monotonic() - t0 < 10.0
    assert section.rows[0].remaining_percent == 75
    _assert_pids_terminated_win32([int(p) for p in pids_file.read_text(encoding="utf-8").splitlines() if p])


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell scheduler runner smoke test")
def test_scheduled_refresh_runner_smoke_with_spaces_and_rotation(tmp_path: Path) -> None:
    shells = [p for p in (shutil.which("pwsh"), shutil.which("powershell.exe")) if p]
    assert shells

    runner = Path(__file__).resolve().parents[1] / "scripts" / "run_scheduled_refresh.ps1"
    work_dir = tmp_path / "work dir with spaces"
    work_dir.mkdir()
    log_dir = tmp_path / "log dir with spaces"
    log_file = log_dir / "sched.log"

    fixture_py = work_dir / "echo tool.py"
    fixture_py.write_text(
        "\n".join([
            "import os, sys",
            "print('STDOUT_OK:' + os.getcwd())",
            "print('ARGS:' + '|'.join(sys.argv[1:]))",
            "print('STDERR_OK', file=sys.stderr)",
            "rc = int(os.environ.get('FIXTURE_EXIT', '0'))",
            "sys.exit(rc)",
        ]),
        encoding="utf-8",
    )
    shim_cmd = work_dir / "run tool.cmd"
    shim_cmd.write_text(f'@echo off\r\n"{sys.executable}" "{fixture_py}" %*\r\n', encoding="utf-8")

    for idx, shell_exe in enumerate(shells):
        host_log = log_dir / f"host_{idx}.log"
        base_cmd = [
            shell_exe,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(runner),
            "-Executable",
            str(shim_cmd),
            "-WorkingDirectory",
            str(work_dir),
            "-LogFile",
            str(host_log),
            "-Arguments",
            "--device",
            "NRF_EPD_7836",
            "--if-changed",
        ]

        ok_res = subprocess.run(base_cmd, capture_output=True, text=True, env={**os.environ, "FIXTURE_EXIT": "0"})
        assert ok_res.returncode == 0
        log_text = host_log.read_text(encoding="utf-8-sig")
        assert "START " in log_text
        assert f"STDOUT_OK:{work_dir}".lower() in log_text.lower()
        assert "ARGS:--device|NRF_EPD_7836|--if-changed" in log_text
        assert "STDERR_OK" in log_text
        assert "END exit=0 elapsed=" in log_text

        fail_res = subprocess.run(base_cmd, capture_output=True, text=True, env={**os.environ, "FIXTURE_EXIT": "1"})
        assert fail_res.returncode == 1
        assert "END exit=1 elapsed=" in host_log.read_text(encoding="utf-8-sig")

    # Relative -LogFile and invalid -WorkingDirectory must still log START + LAUNCH_ERROR + END exit=1 in one file
    rel_dir = tmp_path / "caller cwd"
    rel_dir.mkdir()
    bad_wd_res = subprocess.run(
        [
            shells[0],
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(runner),
            "-Executable",
            str(shim_cmd),
            "-WorkingDirectory",
            str(tmp_path / "does not exist"),
            "-LogFile",
            "relative.log",
            "-Arguments",
            "--device",
            "NRF_EPD_7836",
        ],
        cwd=str(rel_dir),
        capture_output=True,
        text=True,
    )
    assert bad_wd_res.returncode == 1
    rel_log_text = (rel_dir / "relative.log").read_text(encoding="utf-8-sig")
    assert "START " in rel_log_text
    assert "LAUNCH_ERROR" in rel_log_text
    assert "END exit=1 elapsed=" in rel_log_text
    assert not (work_dir / "relative.log").exists()

    # Log rotation when > 1 MiB
    log_file.write_bytes(b"X" * (1048576 + 128))
    rot_res = subprocess.run(
        [
            shells[0],
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(runner),
            "-Executable",
            str(shim_cmd),
            "-WorkingDirectory",
            str(work_dir),
            "-LogFile",
            str(log_file),
            "-Arguments",
            "--device",
            "NRF_EPD_7836",
        ],
        capture_output=True,
        text=True,
        env={**os.environ, "FIXTURE_EXIT": "0"},
    )
    assert rot_res.returncode == 0
    rotated = Path(f"{log_file}.1")
    assert rotated.is_file()
    assert rotated.stat().st_size > 1048576
    assert log_file.stat().st_size < 1048576


@pytest.mark.skipif(sys.platform != "win32", reason="Windows pythonw scheduler runner smoke test")
def test_pythonw_scheduled_refresh_runner_smoke_with_spaces_and_rotation(tmp_path: Path) -> None:
    pythonw_candidate = Path(sys.executable).with_name("pythonw.exe")
    pythonw_exe = str(pythonw_candidate if pythonw_candidate.is_file() else sys.executable)

    runner = Path(__file__).resolve().parents[1] / "scripts" / "run_scheduled_refresh.py"
    work_dir = tmp_path / "work dir with spaces"
    work_dir.mkdir()
    log_dir = tmp_path / "log dir with spaces"
    log_file = log_dir / "sched.log"

    fixture_py = work_dir / "echo tool.py"
    fixture_py.write_text(
        "\n".join([
            "import os, sys",
            "print('STDOUT_OK:' + os.getcwd())",
            "print('ARGS:' + '|'.join(sys.argv[1:]))",
            "print('STDERR_OK', file=sys.stderr)",
            "rc = int(os.environ.get('FIXTURE_EXIT', '0'))",
            "sys.exit(rc)",
        ]),
        encoding="utf-8",
    )
    shim_cmd = work_dir / "run tool.cmd"
    shim_cmd.write_text(f'@echo off\r\n"{sys.executable}" "{fixture_py}" %*\r\n', encoding="utf-8")

    base_cmd = [
        pythonw_exe,
        str(runner),
        "--executable",
        str(shim_cmd),
        "--working-dir",
        str(work_dir),
        "--log-file",
        str(log_file),
        "--",
        "--device",
        "NRF_EPD_7836",
        "--if-changed",
    ]

    ok_res = subprocess.run(base_cmd, capture_output=True, text=True, env={**os.environ, "FIXTURE_EXIT": "0"})
    assert ok_res.returncode == 0
    log_text = log_file.read_text(encoding="utf-8")
    assert "START " in log_text
    assert f"STDOUT_OK:{work_dir}".lower() in log_text.lower()
    assert "ARGS:--device|NRF_EPD_7836|--if-changed" in log_text
    assert "STDERR_OK" in log_text
    assert "END exit=0 elapsed=" in log_text

    fail_res = subprocess.run(base_cmd, capture_output=True, text=True, env={**os.environ, "FIXTURE_EXIT": "1"})
    assert fail_res.returncode == 1
    assert "END exit=1 elapsed=" in log_file.read_text(encoding="utf-8")

    # Relative --log-file and invalid --working-dir must still log START + LAUNCH_ERROR + END exit=1 in one file
    rel_dir = tmp_path / "caller cwd"
    rel_dir.mkdir()
    bad_wd_res = subprocess.run(
        [
            pythonw_exe,
            str(runner),
            "--executable",
            str(shim_cmd),
            "--working-dir",
            str(tmp_path / "does not exist"),
            "--log-file",
            "relative.log",
            "--",
            "--device",
            "NRF_EPD_7836",
            "--if-changed",
        ],
        cwd=str(rel_dir),
        capture_output=True,
        text=True,
    )
    assert bad_wd_res.returncode == 1
    rel_log_text = (rel_dir / "relative.log").read_text(encoding="utf-8")
    assert "START " in rel_log_text
    assert "LAUNCH_ERROR" in rel_log_text
    assert "END exit=1 elapsed=" in rel_log_text
    assert not (work_dir / "relative.log").exists()

    # Log rotation when > 1 MiB
    log_file.write_bytes(b"X" * (1048576 + 128))
    rot_res = subprocess.run(base_cmd, capture_output=True, text=True, env={**os.environ, "FIXTURE_EXIT": "0"})
    assert rot_res.returncode == 0
    rotated = Path(f"{log_file}.1")
    assert rotated.is_file()
    assert rotated.stat().st_size > 1048576
    assert log_file.stat().st_size < 1048576


def _write_cursor_state_db(
    db_path: Path,
    *,
    token: str | None = "secret-bearer-token-xyz",
    backend_url: str | None = "https://api2.cursor.sh",
    cached_team: dict[str, object] | None = None,
) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("CREATE TABLE ItemTable (key TEXT PRIMARY KEY, value BLOB)")
        if token is not None:
            conn.execute("INSERT INTO ItemTable (key, value) VALUES (?, ?)", ("cursorAuth/accessToken", token))
        if backend_url is not None:
            conn.execute(
                "INSERT INTO ItemTable (key, value) VALUES (?, ?)",
                ("cursorAuth/storedServerBackendUrl", backend_url),
            )
        if cached_team is not None:
            conn.execute(
                "INSERT INTO ItemTable (key, value) VALUES (?, ?)",
                ("cursorAuth/cachedTeam", json.dumps(cached_team)),
            )
        conn.commit()
    finally:
        conn.close()


def test_parse_cursor_teams_and_period_usage() -> None:
    assert format_cents_as_dollars(160000) == "$1,600"
    assert format_cents_as_dollars(22692) == "$226.9"
    assert format_cents_as_dollars(22600) == "$226"
    assert format_cents_as_dollars(0) == "$0"

    teams_json = json.dumps({
        "teams": [
            {"id": 10, "name": "Personal", "isEnterprise": False, "hasBilling": False, "isPersonalPlanTeam": True},
            {"id": 42, "name": "Acme Corp", "isEnterprise": True, "hasBilling": True, "isPersonalPlanTeam": False},
            {"id": 99, "name": "Secondary", "isEnterprise": True, "hasBilling": True, "isPersonalPlanTeam": False},
        ]
    })
    assert parse_cursor_teams_json(teams_json) == (42, "Acme Corp")
    assert parse_cursor_teams_json(teams_json, preferred_team_id=99) == (99, "Secondary")

    with pytest.raises(QuotaFetchError) as exc_empty:
        parse_cursor_teams_json('{"teams": []}')
    assert exc_empty.value.reason == "invalid-payload"

    tz = timezone(timedelta(hours=8))
    now = datetime(2026, 12, 2, 12, 0, 0, tzinfo=tz)
    cycle_start_ms = str(int(datetime(2026, 12, 1, 0, 0, 0, tzinfo=tz).timestamp() * 1000))
    cycle_end_ms = str(int(datetime(2027, 1, 1, 0, 0, 0, tzinfo=tz).timestamp() * 1000))

    # Workday counting across billing cycle, weekends, cycle end, and invalid bounds
    assert count_remaining_workdays(cycle_start_ms, cycle_end_ms, now) == 22
    assert count_remaining_workdays(cycle_start_ms, cycle_end_ms, datetime(2026, 12, 5, 10, 0, tzinfo=tz)) == 19
    assert count_remaining_workdays(cycle_start_ms, cycle_end_ms, datetime(2026, 12, 6, 10, 0, tzinfo=tz)) == 19
    assert count_remaining_workdays(cycle_start_ms, cycle_end_ms, datetime(2027, 1, 2, 10, 0, tzinfo=tz)) == 1

    for bad_start, bad_end in [
        (None, cycle_end_ms),
        (cycle_start_ms, None),
        (cycle_end_ms, cycle_start_ms),
        (cycle_start_ms, cycle_start_ms),
        ("not-a-num", cycle_end_ms),
    ]:
        with pytest.raises(QuotaFetchError) as exc_bounds:
            count_remaining_workdays(bad_start, bad_end, now)
        assert exc_bounds.value.reason == "invalid-payload"

    # Today spend parsing (proto3 omitted zero, float rounding, malformed/negative)
    assert parse_cursor_today_spend_cents("{}") == 0
    assert parse_cursor_today_spend_cents('{"totalCostCents": null}') == 0
    assert parse_cursor_today_spend_cents('{"totalCostCents": 519.2235}') == 519
    for bad_today_json in ("not json", "[]", '{"totalCostCents": -1}', '{"totalCostCents": true}', '{"totalCostCents": "5"}'):
        with pytest.raises(QuotaFetchError) as exc_today:
            parse_cursor_today_spend_cents(bad_today_json)
        assert exc_today.value.reason == "invalid-payload"

    # Dynamic daily amortization: pool_at_day_start = 137308 + 519 = 137827; /22 -> 6265 cents ($62.6)
    usage_json = json.dumps({
        "billingCycleStart": cycle_start_ms,
        "billingCycleEnd": cycle_end_ms,
        "spendLimitUsage": {
            "overallLimit": 160000,
            "overallUsed": 22692,
            "overallRemaining": 137308,
        },
    })
    section = parse_cursor_period_usage_json(usage_json, team_name="Acme Corp", today_used_cents=519, now=now)
    assert section.title == "Cursor (Acme Corp)"
    assert section.badge == "CUR"
    assert section.badge_style == BadgeStyle.BLACK
    assert section.subtitle == "01-01重置"
    assert len(section.rows) == 2
    assert section.rows[0].label == "月额度"
    assert section.rows[0].remaining_percent == 86
    assert section.rows[0].reset_text == "已用$226.9 / $1,600"
    assert section.rows[0].used_cents == 22692
    assert section.rows[0].min_delta_pct_floor is None

    assert section.rows[1].label == "今日"
    assert section.rows[1].remaining_percent == 92
    assert section.rows[1].reset_text == "已用$5.2 / $62.6"
    assert section.rows[1].used_cents == 519
    assert section.rows[1].min_delta_pct_floor == 10

    # Overspent today -> 0% remaining
    overspent = parse_cursor_period_usage_json(usage_json, team_name="Acme Corp", today_used_cents=7000, now=now)
    assert overspent.rows[1].remaining_percent == 0
    assert overspent.rows[1].reset_text == "已用$70 / $65.6"

    # Omitted overallRemaining falls back to max(0, overallLimit - overallUsed)
    derived_json = json.dumps({
        "billingCycleStart": int(cycle_start_ms),
        "billingCycleEnd": int(cycle_end_ms),
        "spendLimitUsage": {"overallLimit": 100000, "overallUsed": 25000},
    })
    derived_section = parse_cursor_period_usage_json(derived_json, team_name="Acme Corp", now=now)
    assert derived_section.rows[0].remaining_percent == 75
    assert derived_section.rows[0].reset_text == "已用$250 / $1,000"

    with pytest.raises(QuotaFetchError):
        parse_cursor_period_usage_json(
            json.dumps({
                "billingCycleStart": cycle_start_ms,
                "billingCycleEnd": cycle_end_ms,
                "spendLimitUsage": {"overallLimit": 0, "overallUsed": 0},
            }),
            team_name="Acme Corp",
            now=now,
        )


def test_load_cursor_credentials_and_http_error_redaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    missing_db = tmp_path / "missing.vscdb"
    with pytest.raises(QuotaFetchError) as exc_missing:
        load_cursor_credentials(missing_db)
    assert exc_missing.value.reason == "missing-auth"

    no_token_db = tmp_path / "no_token.vscdb"
    _write_cursor_state_db(no_token_db, token=None)
    with pytest.raises(QuotaFetchError) as exc_no_tok:
        load_cursor_credentials(no_token_db)
    assert exc_no_tok.value.reason == "missing-auth"

    corrupt_db = tmp_path / "corrupt.vscdb"
    corrupt_db.write_text("not sqlite", encoding="utf-8")
    with pytest.raises(QuotaFetchError) as exc_corrupt:
        load_cursor_credentials(corrupt_db)
    assert exc_corrupt.value.reason == "launch-error"

    secret_token = "cur_secret_token_never_leak_12345"
    valid_db = tmp_path / "state.vscdb"
    _write_cursor_state_db(
        valid_db,
        token=secret_token,
        backend_url="https://api2.cursor.sh/",
        cached_team={"teamId": 77, "name": "Vertiv"},
    )
    monkeypatch.setenv("CURSOR_STATE_DB", str(valid_db))
    assert default_cursor_state_db_path() == valid_db
    tok, backend, tid = load_cursor_credentials()
    assert tok == secret_token
    assert backend == "https://api2.cursor.sh"
    assert tid == 77

    # HTTP error containing echoed token must redact token and surface clean QuotaFetchError
    def fake_urlopen(req: object, timeout: int = 30) -> object:
        del req, timeout
        raise urllib.error.HTTPError(
            url="https://api2.cursor.sh/aiserver.v1.DashboardService/GetMe",
            code=401,
            msg="Unauthorized",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(f"bad auth {secret_token}".encode("utf-8")),
        )

    monkeypatch.setattr("epd_ai_quota.cursor.urllib.request.urlopen", fake_urlopen)
    with pytest.raises(QuotaFetchError) as exc_http:
        fetch_cursor(timeout_seconds=10, db_path=valid_db)
    assert exc_http.value.reason == "missing-auth"
    assert secret_token not in str(exc_http.value)
    assert "[REDACTED]" in str(exc_http.value)

    # Full fetch_cursor calls GetMe -> GetTeams -> GetTeamSpend -> paginated GetFilteredUsageEvents
    tz = timezone(timedelta(hours=8))
    now = datetime(2026, 12, 2, 14, 0, 0, tzinfo=tz)
    expected_start_ms, expected_end_ms = local_day_window_ms(now)
    cycle_start_ms = str(int(datetime(2026, 12, 1, 0, 0, 0, tzinfo=tz).timestamp() * 1000))
    cycle_end_ms = str(int(datetime(2027, 1, 1, 0, 0, 0, tzinfo=tz).timestamp() * 1000))
    calls: list[tuple[str, dict[str, object]]] = []

    class _FakeResp:
        def __init__(self, payload: bytes) -> None:
            self._payload = payload

        def read(self) -> bytes:
            return self._payload

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *_: object) -> None:
            return None

    def fake_urlopen_ok(req: urllib.request.Request, timeout: float = 30) -> _FakeResp:
        assert timeout > 0
        body = json.loads(req.data.decode("utf-8")) if req.data else {}
        calls.append((req.full_url, body))
        if req.full_url.endswith("/GetMe"):
            return _FakeResp(
                json.dumps({"email": "alice@vertiv.com", "userId": "9001", "teamId": 42}).encode()
            )
        if req.full_url.endswith("/GetTeams"):
            return _FakeResp(
                json.dumps({
                    "teams": [
                        {"id": 42, "name": "Other", "isEnterprise": True},
                        {"id": 77, "name": "Vertiv", "isEnterprise": True},
                    ]
                }).encode()
            )
        if req.full_url.endswith("/GetTeamSpend"):
            return _FakeResp(
                json.dumps({
                    "subscriptionCycleStart": cycle_start_ms,
                    "nextCycleStart": cycle_end_ms,
                    "teamMemberSpend": [
                        {
                            "userId": 9002,
                            "email": "alice.smith@vertiv.com",
                            "effectivePerUserLimitDollars": 1000,
                            "overallSpendCents": 100,
                        },
                        {
                            "userId": 9001,
                            "email": "alice@vertiv.com",
                            "effectivePerUserLimitDollars": 1600,
                            "overallSpendCents": 22692,
                        },
                    ],
                }).encode()
            )
        if req.full_url.endswith("/GetFilteredUsageEvents"):
            page = body.get("page")
            if page == 1:
                return _FakeResp(
                    json.dumps({
                        "totalUsageEventsCount": 3,
                        "usageEventsDisplay": [
                            {"owningUser": 9001, "chargedCents": 259.4},
                            {"owningUser": 9999, "chargedCents": 9999.0},
                        ],
                    }).encode()
                )
            if page == 2:
                return _FakeResp(
                    json.dumps({
                        "totalUsageEventsCount": 3,
                        "usageEventsDisplay": [
                            {"owningUser": "9001", "chargedCents": 259.4},
                        ],
                    }).encode()
                )
            raise AssertionError(f"Unexpected GetFilteredUsageEvents page: {page}")
        raise AssertionError(f"Unexpected URL: {req.full_url}")

    monkeypatch.setattr("epd_ai_quota.cursor.urllib.request.urlopen", fake_urlopen_ok)
    fetched = fetch_cursor(timeout_seconds=10, db_path=valid_db, now=now)
    assert [url.rsplit("/", 1)[-1] for url, _ in calls] == [
        "GetMe",
        "GetTeams",
        "GetTeamSpend",
        "GetFilteredUsageEvents",
        "GetFilteredUsageEvents",
    ]
    assert calls[0][1] == {}
    assert calls[1][1] == {}
    assert calls[2][1] == {
        "teamId": 77,
        "searchTerm": "alice@vertiv.com",
        "page": 1,
        "pageSize": 20,
    }
    assert calls[3][1] == {
        "teamId": 77,
        "startDate": expected_start_ms,
        "endDate": expected_end_ms,
        "page": 1,
        "pageSize": 500,
        "userId": 9001,
    }
    assert calls[4][1] == {
        "teamId": 77,
        "startDate": expected_start_ms,
        "endDate": expected_end_ms,
        "page": 2,
        "pageSize": 500,
        "userId": 9001,
    }
    # 259.4 + 259.4 = 518.8 -> rounded across pages to 519 cents ($5.2)
    assert [(r.label, r.remaining_percent, r.reset_text) for r in fetched.rows] == [
        ("月额度", 86, "已用$226.9 / $1,600"),
        ("今日", 92, "已用$5.2 / $62.6"),
    ]


def test_load_cursor_cli_credentials_parsing_and_env_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CURSOR_CLI_AUTH_PATH", raising=False)
    monkeypatch.delenv("CURSOR_STATE_DB", raising=False)

    # 1. Missing file -> missing-auth
    missing_auth = tmp_path / "missing_auth.json"
    with pytest.raises(QuotaFetchError) as exc_missing:
        load_cursor_cli_credentials(missing_auth)
    assert exc_missing.value.reason == "missing-auth"

    # 2. Corrupt JSON, non-dict root, non-UTF8 bytes -> missing-auth
    corrupt_auth = tmp_path / "corrupt.json"
    corrupt_auth.write_text("{not json", encoding="utf-8")
    with pytest.raises(QuotaFetchError) as exc_corrupt:
        load_cursor_cli_credentials(corrupt_auth)
    assert exc_corrupt.value.reason == "missing-auth"

    list_root = tmp_path / "list.json"
    list_root.write_text("[]", encoding="utf-8")
    with pytest.raises(QuotaFetchError) as exc_list:
        load_cursor_cli_credentials(list_root)
    assert exc_list.value.reason == "missing-auth"

    bad_utf8 = tmp_path / "bad_utf8.json"
    bad_utf8.write_bytes(b"\xff\xfe\x00")
    with pytest.raises(QuotaFetchError) as exc_utf8:
        load_cursor_cli_credentials(bad_utf8)
    assert exc_utf8.value.reason == "missing-auth"

    # 3. Plain Cursor CLI OS-secret-store placeholder -> missing-auth
    secret_store_placeholder = tmp_path / "os_secret_store.json"
    secret_store_placeholder.write_text(
        json.dumps({"storedIn": "os-secret-store"}),
        encoding="utf-8",
    )
    with pytest.raises(QuotaFetchError) as exc_placeholder:
        load_cursor_cli_credentials(secret_store_placeholder)
    assert exc_placeholder.value.reason == "missing-auth"

    # 4. Grok-backed ~/.grok/auth.json cursor::session format with numeric string cursor_team_id
    grok_auth = tmp_path / "grok_auth.json"
    grok_auth.write_text(
        json.dumps({
            "cursor::session": {
                "key": "cur_cli_grok_token_001",
                "cursor_team_id": "4427858",
                "backendUrl": "https://api2.cursor.sh/",
            }
        }),
        encoding="utf-8",
    )
    assert load_cursor_cli_credentials(grok_auth) == (
        "cur_cli_grok_token_001",
        "https://api2.cursor.sh",
        4427858,
    )

    # Invalid optional cursor_team_id is ignored cleanly -> None
    grok_bad_team = tmp_path / "grok_bad_team.json"
    grok_bad_team.write_text(
        json.dumps({
            "cursor::session": {
                "key": "cur_cli_grok_token_002",
                "cursor_team_id": "not-a-number",
                "backendUrl": "ftp://ignored.invalid",
            }
        }),
        encoding="utf-8",
    )
    assert load_cursor_cli_credentials(grok_bad_team) == (
        "cur_cli_grok_token_002",
        "https://api2.cursor.sh",
        None,
    )

    # 5. Plain Cursor CLI auth.json format (top-level accessToken)
    plain_auth = tmp_path / "plain_auth.json"
    plain_auth.write_text(
        json.dumps({
            "accessToken": "cur_cli_plain_token_003",
            "teamId": 88,
            "backend_url": "https://custom.cursor.example/",
        }),
        encoding="utf-8",
    )
    assert load_cursor_cli_credentials(plain_auth) == (
        "cur_cli_plain_token_003",
        "https://custom.cursor.example",
        88,
    )

    # 6. CURSOR_CLI_AUTH_PATH env override
    monkeypatch.setenv("CURSOR_CLI_AUTH_PATH", str(grok_auth))
    assert default_cursor_cli_auth_path() == grok_auth
    assert load_cursor_credentials() == (
        "cur_cli_grok_token_001",
        "https://api2.cursor.sh",
        4427858,
    )


def test_cursor_default_precedence_and_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CURSOR_CLI_AUTH_PATH", raising=False)
    monkeypatch.delenv("CURSOR_STATE_DB", raising=False)

    grok_auth = tmp_path / "grok" / "auth.json"
    plain_auth = tmp_path / "plain" / "auth.json"
    state_db = tmp_path / "desktop" / "state.vscdb"
    grok_auth.parent.mkdir(parents=True)
    plain_auth.parent.mkdir(parents=True)
    state_db.parent.mkdir(parents=True)

    monkeypatch.setattr("epd_ai_quota.cursor.default_cursor_cli_auth_path", lambda: grok_auth)
    monkeypatch.setattr("epd_ai_quota.cursor._default_cursor_plain_auth_path", lambda: plain_auth)
    monkeypatch.setattr("epd_ai_quota.cursor.default_cursor_state_db_path", lambda: state_db)

    _write_cursor_state_db(
        state_db,
        token="cur_desktop_token",
        backend_url="https://api2.cursor.sh",
        cached_team={"teamId": 77},
    )
    grok_auth.write_text(
        json.dumps({"cursor::session": {"key": "cur_grok_token", "cursor_team_id": "99"}}),
        encoding="utf-8",
    )

    # When both CLI auth and state.vscdb exist, CLI auth wins
    assert load_cursor_credentials() == ("cur_grok_token", "https://api2.cursor.sh", 99)

    # When grok auth is missing and plain auth is os-secret-store placeholder, fall back to state.vscdb
    grok_auth.unlink()
    plain_auth.write_text(json.dumps({"storedIn": "os-secret-store"}), encoding="utf-8")
    assert load_cursor_credentials() == ("cur_desktop_token", "https://api2.cursor.sh", 77)

    # When plain auth has a real accessToken, it takes precedence over state.vscdb
    plain_auth.write_text(json.dumps({"accessToken": "cur_plain_token"}), encoding="utf-8")
    assert load_cursor_credentials() == ("cur_plain_token", "https://api2.cursor.sh", None)

    # When all default sources are missing/corrupt, raise missing-auth
    plain_auth.unlink()
    state_db.write_text("not sqlite", encoding="utf-8")
    with pytest.raises(QuotaFetchError) as exc_all:
        load_cursor_credentials()
    assert exc_all.value.reason == "missing-auth"


def test_fetch_cursor_retries_fallback_candidate_only_on_auth_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CURSOR_CLI_AUTH_PATH", raising=False)
    monkeypatch.delenv("CURSOR_STATE_DB", raising=False)

    cli_token = "cur_cli_expired_secret_token"
    db_token = "cur_db_fresh_secret_token"
    grok_auth = tmp_path / "auth.json"
    plain_auth = tmp_path / "missing_plain.json"
    state_db = tmp_path / "state.vscdb"
    grok_auth.write_text(
        json.dumps({"cursor::session": {"key": cli_token, "cursor_team_id": "77"}}),
        encoding="utf-8",
    )
    _write_cursor_state_db(
        state_db,
        token=db_token,
        backend_url="https://api2.cursor.sh",
        cached_team={"teamId": 77},
    )

    monkeypatch.setattr("epd_ai_quota.cursor.default_cursor_cli_auth_path", lambda: grok_auth)
    monkeypatch.setattr("epd_ai_quota.cursor._default_cursor_plain_auth_path", lambda: plain_auth)
    monkeypatch.setattr("epd_ai_quota.cursor.default_cursor_state_db_path", lambda: state_db)

    tz = timezone(timedelta(hours=8))
    now = datetime(2026, 12, 2, 14, 0, 0, tzinfo=tz)
    cycle_start_ms = str(int(datetime(2026, 12, 1, 0, 0, 0, tzinfo=tz).timestamp() * 1000))
    cycle_end_ms = str(int(datetime(2027, 1, 1, 0, 0, 0, tzinfo=tz).timestamp() * 1000))

    class _FakeResp:
        def __init__(self, payload: bytes) -> None:
            self._payload = payload

        def read(self) -> bytes:
            return self._payload

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *_: object) -> None:
            return None

    seen_auth_headers: list[str] = []

    def fake_urlopen_fallback(req: urllib.request.Request, timeout: float = 30) -> _FakeResp:
        del timeout
        auth = req.get_header("Authorization") or ""
        seen_auth_headers.append(auth)
        if auth == f"Bearer {cli_token}":
            raise urllib.error.HTTPError(
                url=req.full_url,
                code=401,
                msg="Unauthorized",
                hdrs=None,  # type: ignore[arg-type]
                fp=io.BytesIO(f"expired {cli_token}".encode("utf-8")),
            )
        if req.full_url.endswith("/GetMe"):
            return _FakeResp(
                json.dumps({"email": "alice@vertiv.com", "userId": "9001", "teamId": 77}).encode()
            )
        if req.full_url.endswith("/GetTeams"):
            return _FakeResp(
                json.dumps({"teams": [{"id": 77, "name": "Vertiv", "isEnterprise": True}]}).encode()
            )
        if req.full_url.endswith("/GetTeamSpend"):
            return _FakeResp(
                json.dumps({
                    "subscriptionCycleStart": cycle_start_ms,
                    "nextCycleStart": cycle_end_ms,
                    "teamMemberSpend": [
                        {
                            "userId": 9001,
                            "email": "alice@vertiv.com",
                            "effectivePerUserLimitDollars": 1600,
                            "overallSpendCents": 16000,
                        },
                    ],
                }).encode()
            )
        if req.full_url.endswith("/GetFilteredUsageEvents"):
            return _FakeResp(
                json.dumps({"totalUsageEventsCount": 0, "usageEventsDisplay": []}).encode()
            )
        raise AssertionError(f"Unexpected URL: {req.full_url}")

    monkeypatch.setattr("epd_ai_quota.cursor.urllib.request.urlopen", fake_urlopen_fallback)
    section = fetch_cursor(timeout_seconds=10, now=now)
    assert section.title == "Cursor (Vertiv)"
    assert seen_auth_headers[0] == f"Bearer {cli_token}"
    assert seen_auth_headers[1:] == [f"Bearer {db_token}"] * 4

    # All candidates fail with 401 -> raises missing-auth with tokens redacted
    seen_all_fail: list[str] = []

    def fake_urlopen_all_401(req: urllib.request.Request, timeout: float = 30) -> _FakeResp:
        del timeout
        auth = req.get_header("Authorization") or ""
        seen_all_fail.append(auth)
        tok = auth.removeprefix("Bearer ")
        raise urllib.error.HTTPError(
            url=req.full_url,
            code=401,
            msg="Unauthorized",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(f"bad token {tok}".encode("utf-8")),
        )

    monkeypatch.setattr("epd_ai_quota.cursor.urllib.request.urlopen", fake_urlopen_all_401)
    with pytest.raises(QuotaFetchError) as exc_all_401:
        fetch_cursor(timeout_seconds=10, now=now)
    assert exc_all_401.value.reason == "missing-auth"
    assert cli_token not in str(exc_all_401.value)
    assert db_token not in str(exc_all_401.value)
    assert "[REDACTED]" in str(exc_all_401.value)
    assert seen_all_fail == [f"Bearer {cli_token}", f"Bearer {db_token}"]

    # Non-auth failure (HTTP 500 or timeout) on candidate 1 must NOT retry candidate 2
    seen_500: list[str] = []

    def fake_urlopen_500(req: urllib.request.Request, timeout: float = 30) -> _FakeResp:
        del timeout
        seen_500.append(req.get_header("Authorization") or "")
        raise urllib.error.HTTPError(
            url=req.full_url,
            code=500,
            msg="Internal Server Error",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(b"server boom"),
        )

    monkeypatch.setattr("epd_ai_quota.cursor.urllib.request.urlopen", fake_urlopen_500)
    with pytest.raises(QuotaFetchError) as exc_500:
        fetch_cursor(timeout_seconds=10, now=now)
    assert exc_500.value.reason == "provider-error"
    assert seen_500 == [f"Bearer {cli_token}"]

    seen_timeout: list[str] = []

    def fake_urlopen_timeout(req: urllib.request.Request, timeout: float = 30) -> _FakeResp:
        del timeout
        seen_timeout.append(req.get_header("Authorization") or "")
        raise TimeoutError("timed out")

    monkeypatch.setattr("epd_ai_quota.cursor.urllib.request.urlopen", fake_urlopen_timeout)
    with pytest.raises(QuotaFetchError) as exc_timeout:
        fetch_cursor(timeout_seconds=10, now=now)
    assert exc_timeout.value.reason == "timeout"
    assert seen_timeout == [f"Bearer {cli_token}"]


def test_parse_cursor_realtime_endpoints() -> None:
    # parse_cursor_me_json: numeric string userId, int userId, omitted optionals, invalid payloads
    assert parse_cursor_me_json('{"email": " alice@acme.com ", "userId": "9001", "teamId": 42}') == (
        "alice@acme.com",
        9001,
        42,
    )
    assert parse_cursor_me_json('{"email": "bob@acme.com", "userId": 7}') == ("bob@acme.com", 7, None)
    for bad_me in (
        "not json",
        "[]",
        "{}",
        '{"email": "   "}',
        '{"email": 123}',
        '{"email": "a@b.com", "userId": true}',
        '{"email": "a@b.com", "userId": -1}',
        '{"email": "a@b.com", "userId": "abc"}',
        '{"email": "a@b.com", "userId": ""}',
        '{"email": "a@b.com", "userId": 1.5}',
        '{"email": "a@b.com", "teamId": true}',
        '{"email": "a@b.com", "teamId": "42"}',
    ):
        with pytest.raises(QuotaFetchError) as exc_me:
            parse_cursor_me_json(bad_me)
        assert exc_me.value.reason == "invalid-payload"

    tz = timezone(timedelta(hours=8))
    now = datetime(2026, 12, 2, 12, 0, 0, tzinfo=tz)
    cycle_start_ms = str(int(datetime(2026, 12, 1, 0, 0, 0, tzinfo=tz).timestamp() * 1000))
    cycle_end_ms = str(int(datetime(2027, 1, 1, 0, 0, 0, tzinfo=tz).timestamp() * 1000))

    # parse_cursor_team_spend_json: exact email match among multiple rows, fallback fields, proto3 omitted spend=0
    multi_member_json = json.dumps({
        "subscriptionCycleStart": cycle_start_ms,
        "nextCycleStart": cycle_end_ms,
        "teamMemberSpend": [
            {
                "userId": 100,
                "email": "alice.smith@acme.com",
                "effectivePerUserLimitDollars": 500,
                "overallSpendCents": 49900,
            },
            {
                "userId": 200,
                "email": "Alice@Acme.com",
                "effectivePerUserLimitDollars": 1600,
                "overallSpendCents": 22692,
            },
        ],
    })
    section = parse_cursor_team_spend_json(
        multi_member_json,
        user_email="alice@acme.com",
        user_id=None,
        team_name="Acme Corp",
        today_used_cents=519,
        now=now,
    )
    assert section.title == "Cursor (Acme Corp)"
    assert section.subtitle == "01-01重置"
    assert [(r.label, r.remaining_percent, r.reset_text, r.used_cents) for r in section.rows] == [
        ("月额度", 86, "已用$226.9 / $1,600", 22692),
        ("今日", 92, "已用$5.2 / $62.6", 519),
    ]

    # Fallback to monthlyLimitDollars and spendCents, plus omitted spend -> 0
    fallback_json = json.dumps({
        "subscriptionCycleStart": int(cycle_start_ms),
        "nextCycleStart": int(cycle_end_ms),
        "teamMemberSpend": [
            {"userId": 200, "email": "other@acme.com", "monthlyLimitDollars": 1000},
        ],
    })
    zero_spend_section = parse_cursor_team_spend_json(
        fallback_json,
        user_email="alice@acme.com",
        user_id=200,
        team_name="Acme Corp",
        now=now,
    )
    assert zero_spend_section.rows[0].remaining_percent == 100
    assert zero_spend_section.rows[0].reset_text == "已用$0 / $1,000"
    assert zero_spend_section.rows[0].used_cents == 0

    for bad_spend in (
        "not json",
        "{}",
        json.dumps({"subscriptionCycleStart": cycle_start_ms, "teamMemberSpend": []}),
        json.dumps({"subscriptionCycleStart": cycle_start_ms, "nextCycleStart": cycle_end_ms}),
        json.dumps({
            "subscriptionCycleStart": cycle_start_ms,
            "nextCycleStart": cycle_end_ms,
            "teamMemberSpend": [{"userId": 999, "email": "nobody@acme.com", "monthlyLimitDollars": 100}],
        }),
        json.dumps({
            "subscriptionCycleStart": cycle_start_ms,
            "nextCycleStart": cycle_end_ms,
            "teamMemberSpend": [{"userId": 200, "email": "alice@acme.com", "effectivePerUserLimitDollars": 0}],
        }),
        json.dumps({
            "subscriptionCycleStart": cycle_start_ms,
            "nextCycleStart": cycle_end_ms,
            "teamMemberSpend": [
                {"userId": 200, "email": "alice@acme.com", "effectivePerUserLimitDollars": 100, "overallSpendCents": -1}
            ],
        }),
        json.dumps({
            "subscriptionCycleStart": cycle_start_ms,
            "nextCycleStart": cycle_end_ms,
            "teamMemberSpend": [
                {"userId": 200, "email": "alice@acme.com", "effectivePerUserLimitDollars": True}
            ],
        }),
    ):
        with pytest.raises(QuotaFetchError) as exc_spend:
            parse_cursor_team_spend_json(
                bad_spend,
                user_email="alice@acme.com",
                user_id=200,
                team_name="Acme Corp",
                now=now,
            )
        assert exc_spend.value.reason == "invalid-payload"

    # parse_cursor_filtered_usage_page_json: sub-cent float sum, omitted chargedCents=0, owningUser filter
    assert parse_cursor_filtered_usage_page_json("{}") == (0.0, 0, 0)
    page_cents, page_len, total_count = parse_cursor_filtered_usage_page_json(
        json.dumps({
            "totalUsageEventsCount": 5,
            "usageEventsDisplay": [
                {"owningUser": 200, "chargedCents": 0.4},
                {"owningUser": "200"},
                {"owningUser": 200, "chargedCents": 0.4},
                {"owningUser": 999, "chargedCents": 100.0},
            ],
        }),
        user_id=200,
    )
    assert page_cents == pytest.approx(0.8)
    assert page_len == 4
    assert total_count == 5

    for bad_page in (
        "not json",
        "[]",
        '{"totalUsageEventsCount": -1}',
        '{"totalUsageEventsCount": true}',
        '{"usageEventsDisplay": {}}',
        '{"usageEventsDisplay": ["bad"]}',
        '{"usageEventsDisplay": [{"chargedCents": -0.5}]}',
        '{"usageEventsDisplay": [{"chargedCents": true}]}',
        '{"usageEventsDisplay": [{"chargedCents": "1.5"}]}',
    ):
        with pytest.raises(QuotaFetchError) as exc_page:
            parse_cursor_filtered_usage_page_json(bad_page, user_id=200)
        assert exc_page.value.reason == "invalid-payload"


def test_fetch_work_sections_filters_claude_and_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agy_sections = [
        QuotaSection(
            title="Gemini Models",
            badge="AGY",
            badge_style=BadgeStyle.BLACK,
            rows=(QuotaRow(label="5小时", remaining_percent=91, reset_text="1h后"),),
        ),
        QuotaSection(
            title="Claude & GPT",
            badge="AGY",
            badge_style=BadgeStyle.BLACK,
            rows=(QuotaRow(label="5小时", remaining_percent=40, reset_text="2h后"),),
        ),
    ]
    cursor_section = QuotaSection(
        title="Cursor (Vertiv)",
        badge="CUR",
        badge_style=BadgeStyle.BLACK,
        subtitle="01-01重置",
        rows=(QuotaRow(label="月额度", remaining_percent=86, reset_text="已用$226.9 / $1,600", used_cents=22692),),
    )
    codex_section = QuotaSection(
        title="Codex (Plus)",
        badge="GPT",
        badge_style=BadgeStyle.RED,
        rows=(QuotaRow(label="周配额", remaining_percent=83, reset_text="4d后"),),
    )

    monkeypatch.setattr("epd_ai_quota.fetcher.resolve_binary", lambda name, **_: f"/fake/{name}")
    monkeypatch.setattr("epd_ai_quota.fetcher.fetch_antigravity", lambda *_, **__: list(agy_sections))
    monkeypatch.setattr("epd_ai_quota.fetcher.fetch_cursor", lambda **_: cursor_section)
    monkeypatch.setattr("epd_ai_quota.fetcher.fetch_codex", lambda *_, **__: codex_section)

    complete = fetch_work_sections()
    assert complete.status == FetchStatus.COMPLETE
    assert [s.title for s in complete.sections] == ["Gemini Models", "Cursor (Vertiv)", "Codex (Plus)"]
    assert all("Claude" not in s.title for s in complete.sections)

    # Missing Gemini Models from AGY fails with invalid-payload
    monkeypatch.setattr("epd_ai_quota.fetcher.fetch_antigravity", lambda *_, **__: [agy_sections[1]])
    missing_gemini = fetch_work_sections()
    assert missing_gemini.status == FetchStatus.PARTIAL
    assert missing_gemini.failures[0].provider == "agy"
    assert missing_gemini.failures[0].reason == "invalid-payload"

    # Cursor failure fails closed (PARTIAL status)
    monkeypatch.setattr("epd_ai_quota.fetcher.fetch_antigravity", lambda *_, **__: list(agy_sections))

    def fail_cursor(**_: object) -> QuotaSection:
        raise QuotaFetchError("Cursor token missing", reason="missing-auth")

    monkeypatch.setattr("epd_ai_quota.fetcher.fetch_cursor", fail_cursor)
    partial = fetch_work_sections()
    assert partial.status == FetchStatus.PARTIAL
    assert [f.provider for f in partial.failures] == ["cursor"]


def test_work_page_render_footer_and_fingerprint() -> None:
    tz = timezone(timedelta(hours=8))
    now = datetime(2026, 12, 2, 14, 0, 0, tzinfo=tz)
    sections = (
        QuotaSection(
            title="Gemini Models",
            badge="AGY",
            badge_style=BadgeStyle.BLACK,
            rows=(
                QuotaRow(label="5小时", remaining_percent=91, reset_text="1h31m后 (明天 00:05)"),
                QuotaRow(label="周配额", remaining_percent=94, reset_text="6d15h后 (12-08 14:05)"),
            ),
        ),
        QuotaSection(
            title="Cursor (Vertiv)",
            badge="CUR",
            badge_style=BadgeStyle.BLACK,
            subtitle="01-01重置",
            rows=(
                QuotaRow(
                    label="月额度",
                    remaining_percent=86,
                    reset_text="已用$226.9 / $1,600",
                    used_cents=22692,
                ),
                QuotaRow(
                    label="今日",
                    remaining_percent=92,
                    reset_text="已用$5.2 / $62.6",
                    used_cents=519,
                    min_delta_pct_floor=10,
                ),
            ),
        ),
        QuotaSection(
            title="Codex (Plus)",
            badge="GPT",
            badge_style=BadgeStyle.RED,
            rows=(QuotaRow(label="周配额", remaining_percent=83, reset_text="4d13h后 (12-06 12:27)"),),
        ),
    )

    ctx = PageContext(now=now, device_name="NRF_EPD_7836", rssi=-58, prefetched=sections)
    rendered = render_work_page(ctx)
    assert rendered.width == 400
    assert rendered.height == 300
    assert rendered.png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    img = Image.open(io.BytesIO(rendered.png_bytes)).convert("RGB")
    colors = {color for _, color in img.getcolors(maxcolors=16)}
    assert colors == {COLOR_BLACK, COLOR_WHITE, COLOR_RED}

    # Verify footer_source actually drives rendered pixels (work footer != default quota footer)
    quota_footer_rendered = QuotaRenderer().render(
        DashboardSnapshot(generated_at=now, sections=sections, device_name="NRF_EPD_7836", rssi=-58)
    )
    assert rendered.bw_bytes != quota_footer_rendered.bw_bytes

    # work_fingerprint includes used_cents and row min_delta_pct; quota_fingerprint omits both
    work_fp = work_fingerprint(ctx)
    assert len(work_fp) == 5
    assert work_fp[2]["used_cents"] == 22692
    assert "min_delta_pct" not in work_fp[2]
    assert work_fp[3] == {
        "title": "Cursor (Vertiv)",
        "label": "今日",
        "remaining_percent": 92,
        "used_cents": 519,
        "min_delta_pct": 10,
    }
    assert "used_cents" not in work_fp[0]
    quota_ctx = PageContext(now=now, prefetched=(sections[0], sections[2]))
    assert all("used_cents" not in item and "min_delta_pct" not in item for item in quota_fingerprint(quota_ctx))


def test_dollar_spend_refresh_policy_and_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tz = timezone(timedelta(hours=8))
    base_now = datetime(2026, 12, 2, 14, 0, 0, tzinfo=tz)
    later = base_now + timedelta(minutes=15)
    default_policy = RefreshPolicy()
    assert default_policy == RefreshPolicy(min_delta_pct=3, max_stale_seconds=0, min_delta_cents=0)

    prev_items: list[dict[str, object]] = [
        {"title": "Gemini Models", "label": "5小时", "remaining_percent": 90},
        {"title": "Cursor (Vertiv)", "label": "月额度", "remaining_percent": 86, "used_cents": 22692},
        {"title": "Codex (Plus)", "label": "周配额", "remaining_percent": 83},
    ]
    prev = RefreshState(
        device="NRF_EPD_7836",
        target="page:work",
        updated_at=base_now.timestamp(),
        date_key=base_now.date().isoformat(),
        items=prev_items,
    )

    # Default policy (min_delta_cents=0): +$10.50 (1% drop) skips, +$48 (3% drop) triggers "delta"
    spend_10_50 = [
        prev_items[0],
        {"title": "Cursor (Vertiv)", "label": "月额度", "remaining_percent": 85, "used_cents": 23742},
        prev_items[2],
    ]
    d_default_skip = evaluate_quota_refresh(prev, spend_10_50, later, default_policy, target="page:work")
    assert d_default_skip.should_refresh is False
    assert d_default_skip.reason == "unchanged"

    spend_48 = [
        prev_items[0],
        {"title": "Cursor (Vertiv)", "label": "月额度", "remaining_percent": 83, "used_cents": 27492},
        prev_items[2],
    ]
    d_default_pct = evaluate_quota_refresh(prev, spend_48, later, default_policy, target="page:work")
    assert d_default_pct.should_refresh is True
    assert d_default_pct.reason == "delta"

    # Explicit dollar threshold ($10 = 1000 cents): +$5 skips, +$10.50 triggers "spend-delta"
    dollar_policy = RefreshPolicy(min_delta_pct=3, max_stale_seconds=0, min_delta_cents=1000)
    spend_5 = [
        prev_items[0],
        {"title": "Cursor (Vertiv)", "label": "月额度", "remaining_percent": 86, "used_cents": 23192},
        prev_items[2],
    ]
    d_skip = evaluate_quota_refresh(prev, spend_5, later, dollar_policy, target="page:work")
    assert d_skip.should_refresh is False
    assert d_skip.reason == "unchanged"

    d_spend = evaluate_quota_refresh(prev, spend_10_50, later, dollar_policy, target="page:work")
    assert d_spend.should_refresh is True
    assert d_spend.reason == "spend-delta"

    # Explicit $50 threshold skips +$10.50
    high_dollar_policy = RefreshPolicy(min_delta_pct=3, max_stale_seconds=0, min_delta_cents=5000)
    assert evaluate_quota_refresh(prev, spend_10_50, later, high_dollar_policy, target="page:work").should_refresh is False

    # Billing cycle reset: used_cents drops (even if remaining_percent stays 100%) -> quota-reset
    prev_full_pct = RefreshState(
        device="NRF_EPD_7836",
        target="page:work",
        updated_at=base_now.timestamp(),
        date_key=base_now.date().isoformat(),
        items=[{"title": "Cursor (Vertiv)", "label": "月额度", "remaining_percent": 100, "used_cents": 500}],
    )
    cycle_reset_items: list[dict[str, object]] = [
        {"title": "Cursor (Vertiv)", "label": "月额度", "remaining_percent": 100, "used_cents": 0},
    ]
    d_reset = evaluate_quota_refresh(prev_full_pct, cycle_reset_items, later, default_policy, target="page:work")
    assert d_reset.should_refresh is True
    assert d_reset.reason == "quota-reset"

    # State round-trip preserves used_cents
    state_file = tmp_path / "work-state.json"
    save_refresh_state(state_file, prev)
    loaded = load_refresh_state(state_file)
    assert loaded is not None
    assert loaded.items[1]["used_cents"] == 22692

    # Config + CLI --min-delta-dollars defaults and precedence
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    default_opts = parse_args(["--page", "work"])
    assert default_opts.refresh_policy.min_delta_cents == 0

    cfg = tmp_path / "work.toml"
    cfg.write_text('default_page = "work"\nmin_delta_dollars = 12.5\n', encoding="utf-8")
    opts = parse_args(["--config", str(cfg)])
    assert isinstance(opts.target, DynamicPageTarget)
    assert opts.target.page_name == "work"
    assert opts.refresh_policy.min_delta_cents == 1250

    opts_override = parse_args(["--config", str(cfg), "--min-delta-dollars", "50"])
    assert opts_override.refresh_policy.min_delta_cents == 5000

    opts_disable = parse_args(["--config", str(cfg), "--min-delta-dollars", "0"])
    assert opts_disable.refresh_policy.min_delta_cents == 0

    bad_cfg = tmp_path / "bad_dollars.toml"
    bad_cfg.write_text("min_delta_dollars = -1.0\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="min_delta_dollars"):
        load_config(bad_cfg)

    # Row-level min_delta_pct_floor=10 on 今日 skips 4% noise under min_delta_pct=3,
    # while 10% shift, <=30% threshold crossing, and hitting 0% all refresh.
    today_prev = RefreshState(
        device="NRF_EPD_7836",
        target="page:work",
        updated_at=base_now.timestamp(),
        date_key=base_now.date().isoformat(),
        items=[
            {"title": "Cursor (Vertiv)", "label": "月额度", "remaining_percent": 86, "used_cents": 22692},
            {"title": "Cursor (Vertiv)", "label": "今日", "remaining_percent": 92, "used_cents": 519, "min_delta_pct": 10},
        ],
    )
    today_drop_4 = [
        today_prev.items[0],
        {"title": "Cursor (Vertiv)", "label": "今日", "remaining_percent": 88, "used_cents": 750, "min_delta_pct": 10},
    ]
    d_floor_skip = evaluate_quota_refresh(today_prev, today_drop_4, later, default_policy, target="page:work")
    assert d_floor_skip.should_refresh is False
    assert d_floor_skip.reason == "unchanged"

    today_drop_10 = [
        today_prev.items[0],
        {"title": "Cursor (Vertiv)", "label": "今日", "remaining_percent": 82, "used_cents": 1130, "min_delta_pct": 10},
    ]
    d_floor_10 = evaluate_quota_refresh(today_prev, today_drop_10, later, default_policy, target="page:work")
    assert d_floor_10.should_refresh is True
    assert d_floor_10.reason == "delta"

    today_above_30 = RefreshState(
        device="NRF_EPD_7836",
        target="page:work",
        updated_at=base_now.timestamp(),
        date_key=base_now.date().isoformat(),
        items=[
            {"title": "Cursor (Vertiv)", "label": "今日", "remaining_percent": 32, "used_cents": 4260, "min_delta_pct": 10},
        ],
    )
    d_floor_cross = evaluate_quota_refresh(
        today_above_30,
        [{"title": "Cursor (Vertiv)", "label": "今日", "remaining_percent": 29, "used_cents": 4450, "min_delta_pct": 10}],
        later,
        default_policy,
        target="page:work",
    )
    assert d_floor_cross.should_refresh is True
    assert d_floor_cross.reason == "threshold-crossed"

    today_near_zero = RefreshState(
        device="NRF_EPD_7836",
        target="page:work",
        updated_at=base_now.timestamp(),
        date_key=base_now.date().isoformat(),
        items=[
            {"title": "Cursor (Vertiv)", "label": "今日", "remaining_percent": 5, "used_cents": 5950, "min_delta_pct": 10},
        ],
    )
    d_floor_zero = evaluate_quota_refresh(
        today_near_zero,
        [{"title": "Cursor (Vertiv)", "label": "今日", "remaining_percent": 0, "used_cents": 6300, "min_delta_pct": 10}],
        later,
        default_policy,
        target="page:work",
    )
    assert d_floor_zero.should_refresh is True
    assert d_floor_zero.reason == "threshold-crossed"

    # State round-trip preserves min_delta_pct
    floor_state_file = tmp_path / "floor-state.json"
    save_refresh_state(floor_state_file, today_prev)
    loaded_floor = load_refresh_state(floor_state_file)
    assert loaded_floor is not None
    assert loaded_floor.items[1]["min_delta_pct"] == 10


def test_gemini_active_share_and_baseline_reconcile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tz = timezone(timedelta(hours=8))
    fri_early = datetime(2026, 12, 4, 8, 0, 0, tzinfo=tz)  # Friday before 09:30
    thu_morning = datetime(2026, 12, 3, 10, 0, 0, tzinfo=tz)  # Thursday
    thu_late = datetime(2026, 12, 3, 17, 20, 0, tzinfo=tz)  # Thursday 17:20
    tue_afternoon = datetime(2026, 12, 8, 14, 5, 0, tzinfo=tz).timestamp()  # Tuesday 14:05

    # Full morning baseline (Fri 08:00) -> Tue 14:05 (Fri-Mon 13.5h*4 + Tue 4h35m = 58h35m)
    assert _active_window_overlap_seconds(fri_early, datetime(2026, 12, 8, 14, 5, 0, tzinfo=tz)) == pytest.approx(
        (13.5 * 4 + 4 + 35 / 60) * 3600
    )
    assert compute_gemini_daily_share(
        reset_ts=tue_afternoon,
        day_start_at=fri_early.timestamp(),
        tz=tz,
    ) == pytest.approx(13.5 / (58 + 35 / 60))

    # Late afternoon baseline (Thu 17:20) -> Tue 14:05 (Thu 5h40m + Fri-Mon 13.5h*4 + Tue 4h35m = 64h15m)
    assert compute_gemini_daily_share(
        reset_ts=tue_afternoon,
        day_start_at=thu_late.timestamp(),
        tz=tz,
    ) == pytest.approx((5 + 40 / 60) / (5 + 40 / 60 + 13.5 * 4 + 4 + 35 / 60))

    # Unused full 7-day cycle (reset_ts None or < 86400 -> 94.5h window)
    assert compute_gemini_daily_share(reset_ts=None, day_start_at=fri_early.timestamp(), tz=tz) == pytest.approx(
        13.5 / 94.5
    )
    assert compute_gemini_daily_share(reset_ts=0.0, day_start_at=fri_early.timestamp(), tz=tz) == pytest.approx(
        13.5 / 94.5
    )
    thu_1615 = datetime(2026, 12, 3, 16, 15, 0, tzinfo=tz)
    assert compute_gemini_daily_share(reset_ts=None, day_start_at=thu_1615.timestamp(), tz=tz) == pytest.approx(
        (23 - 16.25) / 94.5
    )

    # Weekend -> next week reset gets Saturday's active remainder; expired same-day -> 1.0; past 23:00 -> 0.0
    sat_morning = datetime(2026, 12, 5, 10, 0, 0, tzinfo=tz)
    sat_expired = datetime(2026, 12, 5, 9, 0, 0, tzinfo=tz).timestamp()
    sat_late = datetime(2026, 12, 5, 23, 20, 0, tzinfo=tz)
    assert compute_gemini_daily_share(
        reset_ts=tue_afternoon,
        day_start_at=sat_morning.timestamp(),
        tz=tz,
    ) == pytest.approx(13 / (13 + 13.5 + 13.5 + 4 + 35 / 60))
    assert compute_gemini_daily_share(reset_ts=sat_expired, day_start_at=sat_morning.timestamp(), tz=tz) == 1.0
    assert compute_gemini_daily_share(reset_ts=tue_afternoon, day_start_at=sat_late.timestamp(), tz=tz) == 0.0

    # Expired reset_ts -> 1.0
    expired_ts = datetime(2026, 12, 3, 9, 0, 0, tzinfo=tz).timestamp()
    assert compute_gemini_daily_share(reset_ts=expired_ts, day_start_at=thu_morning.timestamp(), tz=tz) == 1.0

    # Default baseline path respects Path.home()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert default_gemini_baseline_path() == tmp_path / ".cache" / "epd-ai-quota" / "gemini-daily.json"

    # Initial baseline setup locks day_start_at
    b0 = reconcile_gemini_baseline(
        None,
        current_fraction=0.90,
        current_reset_ts=tue_afternoon,
        now=thu_late,
    )
    assert b0.date_key == "2026-12-03"
    assert b0.day_start_fraction == pytest.approx(0.90)
    assert b0.last_fraction == pytest.approx(0.90)
    assert b0.day_start_at == pytest.approx(thu_late.timestamp())

    # Same-day multi-client drop + idempotent repeat poll preserve day_start_at (no clock drift)
    thu_night = datetime(2026, 12, 3, 21, 0, 0, tzinfo=tz)
    b1 = reconcile_gemini_baseline(
        b0,
        current_fraction=0.84,
        current_reset_ts=tue_afternoon,
        now=thu_night,
    )
    assert b1.day_start_fraction == pytest.approx(0.90)
    assert b1.last_fraction == pytest.approx(0.84)
    assert b1.day_start_at == pytest.approx(thu_late.timestamp())
    assert b1.updated_at == pytest.approx(thu_night.timestamp())

    b1_repeat = reconcile_gemini_baseline(
        b1,
        current_fraction=0.84,
        current_reset_ts=tue_afternoon,
        now=thu_night + timedelta(minutes=5),
    )
    assert b1_repeat.day_start_fraction == pytest.approx(0.90)
    assert b1_repeat.last_fraction == pytest.approx(0.84)
    assert b1_repeat.day_start_at == pytest.approx(thu_late.timestamp())

    # Same-day small upward bump (< 0.02) raises day_start_fraction while preserving day_start_at
    b_low = reconcile_gemini_baseline(
        None,
        current_fraction=0.56,
        current_reset_ts=tue_afternoon,
        now=thu_late,
    )
    b_bump = reconcile_gemini_baseline(
        b_low,
        current_fraction=0.58,
        current_reset_ts=tue_afternoon,
        now=thu_night,
    )
    assert b_bump.day_start_fraction == pytest.approx(0.58)
    assert b_bump.last_fraction == pytest.approx(0.58)
    assert b_bump.day_start_at == pytest.approx(thu_late.timestamp())
    b_after_bump = reconcile_gemini_baseline(
        b_bump,
        current_fraction=0.57,
        current_reset_ts=tue_afternoon,
        now=thu_night + timedelta(minutes=5),
    )
    assert b_after_bump.day_start_fraction == pytest.approx(0.58)
    assert b_after_bump.last_fraction == pytest.approx(0.57)
    assert b_after_bump.day_start_at == pytest.approx(thu_late.timestamp())

    # Mid-day weekly reset via reset_ts jump -> resets day_start_fraction to 1.0 and day_start_at to reset time
    reset_obs_time = thu_night + timedelta(minutes=30)
    next_week_reset = datetime(2026, 12, 10, 14, 5, 0, tzinfo=tz).timestamp()
    b_ts_reset = reconcile_gemini_baseline(
        b1,
        current_fraction=0.98,
        current_reset_ts=next_week_reset,
        now=reset_obs_time,
    )
    assert b_ts_reset.day_start_fraction == pytest.approx(1.0)
    assert b_ts_reset.last_fraction == pytest.approx(0.98)
    assert b_ts_reset.day_start_at == pytest.approx(reset_obs_time.timestamp())

    # Mid-day weekly reset via fraction jump (> 0.02) even without reset_ts change -> 1.0 + new day_start_at
    b_frac_reset = reconcile_gemini_baseline(
        b1,
        current_fraction=0.90,
        current_reset_ts=tue_afternoon,
        now=reset_obs_time,
    )
    assert b_frac_reset.day_start_fraction == pytest.approx(1.0)
    assert b_frac_reset.day_start_at == pytest.approx(reset_obs_time.timestamp())

    # Day rollover resets day_start_fraction and day_start_at to new day's sample
    fri_morning = datetime(2026, 12, 4, 9, 0, 0, tzinfo=tz)
    b_next_day = reconcile_gemini_baseline(
        b1,
        current_fraction=0.76,
        current_reset_ts=tue_afternoon,
        now=fri_morning,
    )
    assert b_next_day.date_key == "2026-12-04"
    assert b_next_day.day_start_fraction == pytest.approx(0.76)
    assert b_next_day.last_fraction == pytest.approx(0.76)
    assert b_next_day.day_start_at == pytest.approx(fri_morning.timestamp())

    # Atomic save/load round-trip, legacy v1 migration, and corrupt JSON self-healing
    baseline_file = tmp_path / "nested" / "gemini-daily.json"
    save_gemini_baseline(baseline_file, b1)
    assert load_gemini_baseline(baseline_file) == b1
    assert [p.name for p in baseline_file.parent.iterdir()] == ["gemini-daily.json"]

    # Legacy v1 JSON without day_start_at migrates cleanly via updated_at
    write_json_atomic(
        baseline_file,
        {
            "date_key": "2026-12-03",
            "reset_ts": tue_afternoon,
            "day_start_fraction": 0.9,
            "last_fraction": 0.84,
            "updated_at": thu_late.timestamp(),
        },
    )
    migrated = load_gemini_baseline(baseline_file)
    assert migrated is not None
    assert migrated.day_start_at == pytest.approx(thu_late.timestamp())

    # Explicit invalid day_start_at self-heals to None
    for bad_val in (None, True, "bad"):
        write_json_atomic(
            baseline_file,
            {
                "date_key": "2026-12-03",
                "reset_ts": tue_afternoon,
                "day_start_fraction": 0.9,
                "last_fraction": 0.84,
                "updated_at": thu_late.timestamp(),
                "day_start_at": bad_val,
            },
        )
        assert load_gemini_baseline(baseline_file) is None

    baseline_file.write_text("{corrupt json", encoding="utf-8")
    assert load_gemini_baseline(baseline_file) is None

    write_json_atomic(baseline_file, {"date_key": "", "day_start_fraction": 0.9, "last_fraction": 0.8, "updated_at": 1.0})
    assert load_gemini_baseline(baseline_file) is None

    write_json_atomic(baseline_file, {"date_key": "2026-12-03", "day_start_fraction": 1.2, "last_fraction": 0.8, "updated_at": 1.0})
    assert load_gemini_baseline(baseline_file) is None

    write_json_atomic(baseline_file, {"date_key": "2026-12-03", "day_start_fraction": True, "last_fraction": 0.8, "updated_at": 1.0})
    assert load_gemini_baseline(baseline_file) is None

    assert load_gemini_baseline(tmp_path / "missing.json") is None
    with pytest.raises(ValueError):
        GeminiDailyBaseline(
            date_key="2026-12-03",
            reset_ts=None,
            day_start_fraction=float("nan"),
            last_fraction=0.5,
            updated_at=1.0,
            day_start_at=1.0,
        )
    with pytest.raises(ValueError):
        GeminiDailyBaseline(
            date_key="2026-12-03",
            reset_ts=None,
            day_start_fraction=0.5,
            last_fraction=0.5,
            updated_at=1.0,
            day_start_at=float("nan"),
        )


def test_build_gemini_daily_row_formatting_and_clamp() -> None:
    tz = timezone(timedelta(hours=8))
    thu_early = datetime(2026, 12, 3, 9, 0, 0, tzinfo=tz)
    thu_late = datetime(2026, 12, 3, 17, 20, 0, tzinfo=tz)
    thu_night = datetime(2026, 12, 3, 21, 0, 0, tzinfo=tz)
    tue_afternoon = datetime(2026, 12, 8, 14, 5, 0, tzinfo=tz).timestamp()

    assert format_quota_pct(0.0) == "0%"
    assert format_quota_pct(20.0) == "20%"
    assert format_quota_pct(19.99) == "20%"
    assert format_quota_pct(2.44) == "2.4%"
    assert format_quota_pct(16.1) == "16.1%"

    # Unused 7-day cycle from <= 09:30 -> 1/7 (~14.3%) daily share: 100% * (1/7) = 14.3% budget; 10% used -> 30% remaining
    row = build_gemini_daily_row(
        current_fraction=0.90,
        day_start_fraction=1.0,
        reset_ts=None,
        day_start_at=thu_early.timestamp(),
        now=thu_early,
    )
    assert row.label == "今日"
    assert row.remaining_percent == 30
    assert row.reset_text == "已用10% / 14.3%"
    assert row.min_delta_pct_floor == 10

    # Decimal formatting: 80.5% * (1/7) = 11.5% budget, 2.4% used -> 79% remaining
    decimal_row = build_gemini_daily_row(
        current_fraction=0.781,
        day_start_fraction=0.805,
        reset_ts=None,
        day_start_at=thu_early.timestamp(),
        now=thu_early,
    )
    assert decimal_row.reset_text == "已用2.4% / 11.5%"
    assert decimal_row.remaining_percent == 79

    # Over-budget clamps remaining_percent to 0
    over_row = build_gemini_daily_row(
        current_fraction=0.70,
        day_start_fraction=1.0,
        reset_ts=None,
        day_start_at=thu_early.timestamp(),
        now=thu_early,
    )
    assert over_row.remaining_percent == 0
    assert over_row.reset_text == "已用30% / 14.3%"

    # Same-day later poll (21:00) with locked day_start_at (17:20) preserves identical budget and 100% remaining
    at_start_row = build_gemini_daily_row(
        current_fraction=0.80,
        day_start_fraction=0.80,
        reset_ts=tue_afternoon,
        day_start_at=thu_late.timestamp(),
        now=thu_late,
    )
    later_poll_row = build_gemini_daily_row(
        current_fraction=0.80,
        day_start_fraction=0.80,
        reset_ts=tue_afternoon,
        day_start_at=thu_late.timestamp(),
        now=thu_night,
    )
    assert later_poll_row == at_start_row
    assert later_poll_row.remaining_percent == 100
    assert later_poll_row.reset_text == "已用0% / 7.1%"


def test_fetch_antigravity_updates_gemini_daily_baseline(tmp_path: Path) -> None:
    tz = timezone(timedelta(hours=8))
    now1 = datetime(2026, 12, 3, 10, 0, 0, tzinfo=tz)
    now2 = datetime(2026, 12, 3, 15, 0, 0, tzinfo=tz)
    # 2026-12-08 14:05 CST == 2026-12-08T06:05:00Z -> Thu 10:00..Tue 14:05 = 71h35m active hours
    state_counter = tmp_path / "agy_calls.txt"
    baseline_path = tmp_path / "gemini-daily.json"

    script_body = f"""
import json
from pathlib import Path

counter_path = Path({str(state_counter)!r})
calls = int(counter_path.read_text(encoding="utf-8")) if counter_path.exists() else 0
calls += 1
counter_path.write_text(str(calls), encoding="utf-8")

weekly_frac = 0.80 if calls == 1 else 0.70
payload = {{
    "status": "SUCCESS",
    "command": {{
        "name": "usage",
        "data": {{
            "groups": [
                {{
                    "name": "Gemini Models",
                    "buckets": [
                        {{
                            "id": "gemini-5h",
                            "window": "5h",
                            "remaining_fraction": 0.90,
                            "reset_time": "2026-12-03T07:05:00Z",
                        }},
                        {{
                            "id": "gemini-weekly",
                            "window": "weekly",
                            "remaining_fraction": weekly_frac,
                            "reset_time": "2026-12-08T06:05:00Z",
                        }},
                    ],
                }},
                {{
                    "name": "Claude and GPT models (3P Orch)",
                    "buckets": [
                        {{
                            "id": "3p-5h",
                            "window": "5h",
                            "remaining_fraction": 1.0,
                            "reset_time": "1970-01-01T00:00:00Z",
                        }},
                        {{
                            "id": "3p-weekly",
                            "window": "weekly",
                            "remaining_fraction": 0.95,
                            "reset_time": "2026-12-06T04:07:00Z",
                        }},
                    ],
                }},
            ]
        }},
    }},
}}
print(json.dumps(payload))
"""
    if sys.platform == "win32":
        agy_shim = _write_python_cmd_shim(tmp_path, "agy_daily", script_body)
    else:
        agy_shim = tmp_path / "agy_daily"
        agy_shim.write_text(f"#!{sys.executable}\n{script_body}", encoding="utf-8")
        agy_shim.chmod(0o755)

    first = fetch_antigravity(str(agy_shim), daily_baseline_path=baseline_path, now=now1)
    assert [s.title for s in first] == ["Gemini Models", "Claude & GPT"]
    assert [r.label for r in first[0].rows] == ["5小时", "周配额", "今日"]
    assert first[0].rows[2] == QuotaRow(
        label="今日",
        remaining_percent=100,
        reset_text="已用0% / 14.5%",
        min_delta_pct_floor=10,
    )
    assert [r.label for r in first[1].rows] == ["5小时", "周配额"]

    second = fetch_antigravity(str(agy_shim), daily_baseline_path=baseline_path, now=now2)
    assert second[0].rows[1].remaining_percent == 70
    assert second[0].rows[2] == QuotaRow(
        label="今日",
        remaining_percent=31,
        reset_text="已用10% / 14.5%",
        min_delta_pct_floor=10,
    )

    saved = load_gemini_baseline(baseline_path)
    assert saved is not None
    assert saved.day_start_fraction == pytest.approx(0.80)
    assert saved.last_fraction == pytest.approx(0.70)
    assert saved.day_start_at == pytest.approx(now1.timestamp())


def test_fetch_antigravity_disables_cli_auto_update(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_record = tmp_path / "agy_env.json"
    baseline_path = tmp_path / "gemini-daily.json"
    now = datetime(2026, 12, 3, 10, 0, 0, tzinfo=timezone(timedelta(hours=8)))

    script_body = f"""
import json
import os
from pathlib import Path

Path({str(env_record)!r}).write_text(
    json.dumps({{"AGY_CLI_DISABLE_AUTO_UPDATE": os.environ.get("AGY_CLI_DISABLE_AUTO_UPDATE")}}),
    encoding="utf-8",
)
payload = {{
    "status": "SUCCESS",
    "command": {{
        "name": "usage",
        "data": {{
            "groups": [
                {{
                    "name": "Gemini Models",
                    "buckets": [
                        {{
                            "id": "gemini-5h",
                            "window": "5h",
                            "remaining_fraction": 0.90,
                            "reset_time": "2026-12-03T07:05:00Z",
                        }},
                        {{
                            "id": "gemini-weekly",
                            "window": "weekly",
                            "remaining_fraction": 0.80,
                            "reset_time": "2026-12-08T06:05:00Z",
                        }},
                    ],
                }},
                {{
                    "name": "Claude and GPT models (3P Orch)",
                    "buckets": [
                        {{
                            "id": "3p-5h",
                            "window": "5h",
                            "remaining_fraction": 1.0,
                            "reset_time": "1970-01-01T00:00:00Z",
                        }},
                        {{
                            "id": "3p-weekly",
                            "window": "weekly",
                            "remaining_fraction": 0.95,
                            "reset_time": "2026-12-06T04:07:00Z",
                        }},
                    ],
                }},
            ]
        }},
    }},
}}
print(json.dumps(payload))
"""
    if sys.platform == "win32":
        agy_shim = _write_python_cmd_shim(tmp_path, "agy_env_check", script_body)
    else:
        agy_shim = tmp_path / "agy_env_check"
        agy_shim.write_text(f"#!{sys.executable}\n{script_body}", encoding="utf-8")
        agy_shim.chmod(0o755)

    for parent_value in (None, "1", "0"):
        env_record.unlink(missing_ok=True)
        if parent_value is None:
            monkeypatch.delenv("AGY_CLI_DISABLE_AUTO_UPDATE", raising=False)
        else:
            monkeypatch.setenv("AGY_CLI_DISABLE_AUTO_UPDATE", parent_value)
        sections = fetch_antigravity(str(agy_shim), daily_baseline_path=baseline_path, now=now)
        assert [s.title for s in sections] == ["Gemini Models", "Claude & GPT"]
        assert json.loads(env_record.read_text(encoding="utf-8")) == {
            "AGY_CLI_DISABLE_AUTO_UPDATE": "true"
        }


def test_renderer_three_row_layouts_work_and_quota() -> None:
    # Pure layout geometry checks (legacy preserved + compact 3-row layouts fit above y=275)
    assert _compute_card_layout([2, 2, 2]) == [(39, 74), (118, 74), (197, 74)]
    assert _compute_card_layout([2, 2, 1]) == [(40, 79), (125, 79), (210, 59)]
    work_layout = _compute_card_layout([3, 2, 1])
    assert work_layout == [(38, 88), (130, 74), (208, 62)]
    assert work_layout[-1][0] + work_layout[-1][1] <= 272

    quota_layout = _compute_card_layout([3, 2, 2])
    assert quota_layout == [(38, 87), (129, 69), (202, 69)]
    assert quota_layout[-1][0] + quota_layout[-1][1] <= 272

    tz = timezone(timedelta(hours=8))
    now = datetime(2026, 12, 3, 15, 30, 0, tzinfo=tz)
    gemini_3row = QuotaSection(
        title="Gemini Models",
        badge="AGY",
        badge_style=BadgeStyle.BLACK,
        rows=(
            QuotaRow(label="5小时", remaining_percent=91, reset_text="1h31m后 (明天 00:05)"),
            QuotaRow(label="周配额", remaining_percent=70, reset_text="5d15h后 (12-08 14:05)"),
            QuotaRow(label="今日", remaining_percent=50, reset_text="已用10% / 20%", min_delta_pct_floor=10),
        ),
    )
    cursor_2row = QuotaSection(
        title="Cursor (Vertiv)",
        badge="CUR",
        badge_style=BadgeStyle.BLACK,
        subtitle="01-01重置",
        rows=(
            QuotaRow(label="月额度", remaining_percent=86, reset_text="已用$226.9 / $1,600", used_cents=22692),
            QuotaRow(label="今日", remaining_percent=92, reset_text="已用$5.2 / $62.6", used_cents=519, min_delta_pct_floor=10),
        ),
    )
    claude_2row = QuotaSection(
        title="Claude & GPT",
        badge="AGY",
        badge_style=BadgeStyle.BLACK,
        rows=(
            QuotaRow(label="5小时", remaining_percent=100, reset_text="满额未用"),
            QuotaRow(label="周配额", remaining_percent=18, reset_text="2d20h后 (12-06 12:07)"),
        ),
    )
    codex_1row = QuotaSection(
        title="Codex (Plus)",
        badge="GPT",
        badge_style=BadgeStyle.RED,
        rows=(QuotaRow(label="周配额", remaining_percent=83, reset_text="2d21h后 (12-06 12:27)"),),
    )
    codex_2row = QuotaSection(
        title="Codex (Plus)",
        badge="GPT",
        badge_style=BadgeStyle.RED,
        rows=(
            QuotaRow(label="5小时", remaining_percent=100, reset_text="满额未用"),
            QuotaRow(label="周配额", remaining_percent=19, reset_text="2d21h后 (12-06 12:27)"),
        ),
    )

    for sections in (
        (gemini_3row, cursor_2row, codex_1row),   # work: 3+2+1
        (gemini_3row, claude_2row, codex_2row),  # quota: 3+2+2
    ):
        rendered = QuotaRenderer().render(
            DashboardSnapshot(
                generated_at=now,
                sections=sections,
                battery=BatteryReading.from_percent(88),
                device_name="NRF_EPD_7836",
                rssi=-58,
            )
        )
        assert rendered.width == 400
        assert rendered.height == 300
        assert len(rendered.bw_bytes) == 15_000
        assert len(rendered.red_bytes) == 15_000
        assert rendered.png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        img = Image.open(io.BytesIO(rendered.png_bytes)).convert("RGB")
        assert img.size == (400, 300)
        colors = {color for _, color in img.getcolors(maxcolors=16)}
        assert colors == {COLOR_BLACK, COLOR_WHITE, COLOR_RED}
