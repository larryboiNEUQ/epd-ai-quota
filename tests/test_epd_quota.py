"""Behavior tests for epd-ai-quota."""

from __future__ import annotations

import io
import json
from datetime import date, datetime, timedelta, timezone

import pytest
from PIL import Image

from epd_ai_quota.ble import build_write_image_packets, parse_init_notification
from epd_ai_quota.cli import parse_args
from epd_ai_quota.fetcher import (
    QuotaFetchError,
    format_reset_date,
    parse_antigravity_usage_json,
    parse_codex_rate_limits_result,
)
from epd_ai_quota.lunar import format_lunar_date
from epd_ai_quota.models import BadgeStyle, BatteryReading, DashboardSnapshot, EpdProtocol, QuotaRow, QuotaSection
from epd_ai_quota.renderer import COLOR_BLACK, COLOR_RED, COLOR_WHITE, EpdRenderer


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

    rendered = EpdRenderer().render(snapshot)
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


def test_cli_parse_args_defaults() -> None:
    opts = parse_args(["--preview-only"])
    assert opts.device_name == "NRF_EPD_7836"
    assert opts.preview_only is True
    assert opts.preview_path == "preview.png"
    assert opts.timeout_seconds == 30
