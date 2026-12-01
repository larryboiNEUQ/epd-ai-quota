"""Behavior tests for epd-ai-quota."""

from __future__ import annotations

import io
import json
import struct
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from PIL import Image

from epd_ai_quota.ble import build_set_time_packet, build_write_image_packets, parse_init_notification
from epd_ai_quota.cli import main, parse_args
from epd_ai_quota.config import ConfigError, load_config
from epd_ai_quota.fetcher import (
    QuotaFetchError,
    format_reset_date,
    parse_antigravity_usage_json,
    parse_codex_rate_limits_result,
)
from epd_ai_quota.imaging import COLOR_BLACK, COLOR_RED, COLOR_WHITE, render_static_image
from epd_ai_quota.lunar import format_lunar_date
from epd_ai_quota.models import (
    BadgeStyle,
    BatteryReading,
    DashboardSnapshot,
    DynamicPageTarget,
    EpdProtocol,
    FirmwareDisplayMode,
    FirmwareModeTarget,
    ImageFit,
    QuotaRow,
    QuotaSection,
    StaticImageTarget,
)
from epd_ai_quota.pages import list_pages, resolve_page
from epd_ai_quota.pages.quota import QuotaRenderer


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


def test_page_registry_resolve_and_list() -> None:
    pages = list_pages()
    assert [p.name for p in pages] == ["quota"]

    quota_page = resolve_page("quota")
    alias_page = resolve_page("ai-quota")
    assert quota_page is alias_page
    assert resolve_page("QUOTA") is quota_page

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
    assert isinstance(opts.target, DynamicPageTarget)
    assert opts.target.page_name == "quota"
