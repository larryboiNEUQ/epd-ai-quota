"""Dynamic 'quota' page rendering Antigravity and Codex quotas."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import Sequence

from PIL import Image, ImageDraw, ImageFont

from ..fetcher import QuotaFetchError, fetch_all_sections
from ..imaging import (
    COLOR_BLACK,
    COLOR_RED,
    COLOR_WHITE,
    EPD_HEIGHT,
    EPD_WIDTH,
    FontBook,
    image_to_png_bytes,
    quantize_and_pack_bwr,
)
from ..lunar import format_lunar_date
from ..models import (
    BadgeStyle,
    BatteryReading,
    DashboardSnapshot,
    FetchStatus,
    QuotaFetchResult,
    QuotaRow,
    QuotaSection,
    RenderedEpdImage,
)
from . import PageContext, PageDefinition, register_page

_WEEKDAYS_ZH: tuple[str, ...] = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def format_header_date_weekday(dt: object) -> str:
    """Format e.g. '2026年12月1日 周二'."""
    weekday = _WEEKDAYS_ZH[dt.weekday()]  # type: ignore[attr-defined]
    return f"{dt.year}年{dt.month}月{dt.day}日 {weekday}"  # type: ignore[attr-defined]


def format_header_right_text(dt: datetime) -> str:
    """Format e.g. '十月廿三 更新于22:55'."""
    return f"{format_lunar_date(dt.date())} 更新于{dt:%H:%M}"


def _compute_card_layout(row_counts: Sequence[int]) -> list[tuple[int, int]]:
    """Compute (card_y, card_h) pairs for up to 3 cards inside y=38..272."""
    counts = [max(0, min(3, c)) for c in row_counts]
    if not counts:
        return []
    if not any(c >= 3 for c in counts):
        if len(counts) >= 3 and counts[2] >= 2:
            return [(39, 74), (118, 74), (197, 74)][: len(counts)]
        return [(40, 79), (125, 79), (210, 59)][: len(counts)]

    if tuple(counts) == (3, 2, 1):
        return [(38, 88), (130, 74), (208, 62)]

    heights = {3: 87, 2: 69, 1: 58, 0: 58}
    y = 38
    gap = 4
    layout: list[tuple[int, int]] = []
    for count in counts:
        card_h = heights[count]
        layout.append((y, card_h))
        y += card_h + gap
    return layout


class QuotaRenderer:
    """Renders a DashboardSnapshot to quantized 400x300 BWR bitmaps and PNG bytes."""

    def __init__(self) -> None:
        self._fonts = FontBook()

    def render(self, snapshot: DashboardSnapshot) -> RenderedEpdImage:
        canvas = Image.new("RGB", (EPD_WIDTH, EPD_HEIGHT), COLOR_WHITE)
        dark_bg_mask = Image.new("L", (EPD_WIDTH, EPD_HEIGHT), 0)
        draw = ImageDraw.Draw(canvas)
        mask_draw = ImageDraw.Draw(dark_bg_mask)

        self._draw_header(draw, mask_draw, snapshot)
        self._draw_cards(draw, mask_draw, snapshot.sections)
        self._draw_footer(draw, snapshot)

        quantized, bw_bytes, red_bytes = quantize_and_pack_bwr(canvas, dark_bg_mask=dark_bg_mask)
        return RenderedEpdImage(
            width=EPD_WIDTH,
            height=EPD_HEIGHT,
            bw_bytes=bw_bytes,
            red_bytes=red_bytes,
            png_bytes=image_to_png_bytes(quantized),
        )

    def _text_width(self, draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont) -> float:
        bbox = draw.textbbox((0, 0), text, font=font)
        return float(bbox[2] - bbox[0])

    def _draw_header(
        self,
        draw: ImageDraw.ImageDraw,
        mask_draw: ImageDraw.ImageDraw,
        snapshot: DashboardSnapshot,
    ) -> None:
        # Top full-black header bar (y=0..34, height=34)
        draw.rectangle([0, 0, EPD_WIDTH - 1, 33], fill=COLOR_BLACK)
        mask_draw.rectangle([0, 0, EPD_WIDTH - 1, 33], fill=255)

        dt = snapshot.generated_at
        left_text = format_header_date_weekday(dt)
        left_font = self._fonts.get(12, bold=True)
        draw.text((8, 17), left_text, font=left_font, fill=COLOR_WHITE, anchor="lm")
        left_end = 8 + self._text_width(draw, left_text, left_font)

        # Right side: optional battery icon + text, plus lunar date + 更新于HH:MM
        right_time = format_header_right_text(dt)
        right_font = self._fonts.get(11, bold=True)

        right_cursor = float(EPD_WIDTH - 8)
        draw.text((right_cursor, 17), right_time, font=right_font, fill=COLOR_WHITE, anchor="rm")
        right_cursor -= self._text_width(draw, right_time, right_font) + 7

        if snapshot.battery is not None:
            right_cursor = self._draw_header_battery(draw, snapshot.battery, right_cursor, right_font)

        # Middle red rounded pill ("AI 额度") centered cleanly in available space
        pill_w = 54
        pill_h = 20
        center_x = (left_end + right_cursor) / 2.0
        pill_x = round(max(left_end + 6, min(right_cursor - pill_w - 6, center_x - pill_w / 2.0)))
        pill_y = 7
        draw.rounded_rectangle(
            [pill_x, pill_y, pill_x + pill_w, pill_y + pill_h],
            radius=4,
            fill=COLOR_RED,
        )
        pill_font = self._fonts.get(12, bold=True)
        draw.text((pill_x + pill_w / 2.0, pill_y + pill_h / 2.0), "AI 额度", font=pill_font, fill=COLOR_WHITE, anchor="mm")

    def _draw_header_battery(
        self,
        draw: ImageDraw.ImageDraw,
        battery: BatteryReading,
        right_x: float,
        font: ImageFont.ImageFont,
    ) -> float:
        bat_text = battery.display_text
        bat_w = self._text_width(draw, bat_text, font)
        draw.text((right_x, 17), bat_text, font=font, fill=COLOR_WHITE, anchor="rm")
        icon_right = right_x - bat_w - 4

        icon_w = 14
        icon_h = 9
        icon_x = round(icon_right - icon_w - 2)
        icon_y = 13
        draw.rectangle([icon_x, icon_y, icon_x + icon_w, icon_y + icon_h], outline=COLOR_WHITE, width=1)
        draw.rectangle([icon_x + icon_w + 1, icon_y + 2, icon_x + icon_w + 2, icon_y + 6], fill=COLOR_WHITE)

        inner_max_w = icon_w - 4
        inner_w = max(1, round(inner_max_w * battery.fill_ratio))
        fill_color = COLOR_RED if battery.is_low else COLOR_WHITE
        draw.rectangle([icon_x + 2, icon_y + 2, icon_x + 2 + inner_w, icon_y + icon_h - 2], fill=fill_color)
        return float(icon_x - 6)

    def _draw_cards(
        self,
        draw: ImageDraw.ImageDraw,
        mask_draw: ImageDraw.ImageDraw,
        sections: Sequence[QuotaSection],
    ) -> None:
        visible = list(sections[:3])
        if not visible:
            return

        card_x = 8
        card_w = 384
        layout = _compute_card_layout([len(section.rows[:3]) for section in visible])

        for idx, section in enumerate(visible):
            card_y, card_h = layout[idx]
            draw.rounded_rectangle(
                [card_x, card_y, card_x + card_w, card_y + card_h],
                radius=5,
                outline=COLOR_BLACK,
                width=2,
            )
            # Pill badge (AGY black / GPT red)
            badge_x = card_x + 9
            badge_y = card_y + 7
            badge_w = 34
            badge_h = 17
            badge_color = COLOR_RED if section.badge_style == BadgeStyle.RED else COLOR_BLACK
            draw.rounded_rectangle(
                [badge_x, badge_y, badge_x + badge_w, badge_y + badge_h],
                radius=3,
                fill=badge_color,
            )
            mask_draw.rounded_rectangle(
                [badge_x, badge_y, badge_x + badge_w, badge_y + badge_h],
                radius=3,
                fill=255,
            )
            badge_font = self._fonts.get(10, bold=True)
            draw.text(
                (badge_x + badge_w / 2.0, badge_y + badge_h / 2.0),
                section.badge,
                font=badge_font,
                fill=COLOR_WHITE,
                anchor="mm",
            )

            title_font = self._fonts.get(13, bold=True)
            draw.text((badge_x + badge_w + 7, badge_y + badge_h / 2.0), section.title, font=title_font, fill=COLOR_BLACK, anchor="lm")

            if section.subtitle:
                sub_font = self._fonts.get(10, bold=False)
                draw.text((card_x + card_w - 10, badge_y + badge_h / 2.0), section.subtitle, font=sub_font, fill=COLOR_BLACK, anchor="rm")

            rows = list(section.rows[:3])
            if len(rows) == 1:
                row_y = card_y + (34 if card_h <= 62 else 41)
                self._draw_quota_row(draw, rows[0], card_x, card_w, row_y)
            elif len(rows) == 2:
                row_step = 22 if card_h >= 78 else (21 if card_h >= 73 else 20)
                start_row_y = card_y + (31 if card_h >= 78 else (29 if card_h >= 73 else 28))
                for row_idx, row in enumerate(rows):
                    self._draw_quota_row(draw, row, card_x, card_w, start_row_y + row_idx * row_step)
            elif len(rows) >= 3:
                row_step = 19
                start_row_y = card_y + 27
                for row_idx, row in enumerate(rows):
                    self._draw_quota_row(draw, row, card_x, card_w, start_row_y + row_idx * row_step)

    def _draw_quota_row(
        self,
        draw: ImageDraw.ImageDraw,
        row: QuotaRow,
        card_x: int,
        card_w: int,
        row_top_y: int,
    ) -> None:
        center_y = row_top_y + 8
        is_low = row.remaining_percent <= 20
        accent = COLOR_RED if is_low else COLOR_BLACK

        label_font = self._fonts.get(11, bold=False)
        draw.text((card_x + 10, center_y), row.label, font=label_font, fill=COLOR_BLACK, anchor="lm")

        # Progress bar
        bar_x = card_x + 54
        bar_y = row_top_y + 2
        bar_w = 114
        bar_h = 11
        draw.rectangle([bar_x, bar_y, bar_x + bar_w, bar_y + bar_h], outline=COLOR_BLACK, width=1)
        inner_max_w = bar_w - 4
        fill_w = round((inner_max_w * row.remaining_percent) / 100.0)
        if fill_w > 0:
            draw.rectangle([bar_x + 2, bar_y + 2, bar_x + 2 + fill_w, bar_y + bar_h - 2], fill=accent)

        pct_font = self._fonts.get(12, bold=True)
        draw.text((card_x + 209, center_y), f"{row.remaining_percent}%", font=pct_font, fill=accent, anchor="rm")

        reset_font = self._fonts.get(11, bold=False)
        draw.text((card_x + card_w - 10, center_y), row.reset_text, font=reset_font, fill=COLOR_BLACK, anchor="rm")

    def _draw_footer(self, draw: ImageDraw.ImageDraw, snapshot: DashboardSnapshot) -> None:
        draw.line([8, 275, EPD_WIDTH - 9, 275], fill=COLOR_BLACK, width=1)

        left_font = self._fonts.get(10, bold=False)
        draw.text((8, 286), snapshot.footer_source, font=left_font, fill=COLOR_BLACK, anchor="lm")

        right_label = snapshot.device_name
        if snapshot.rssi is not None:
            right_label = f"{right_label} · {snapshot.rssi}dBm"
        right_font = self._fonts.get(11, bold=True)
        draw.text((EPD_WIDTH - 8, 286), right_label, font=right_font, fill=COLOR_RED, anchor="rm")


def require_complete_sections(result: QuotaFetchResult) -> tuple[QuotaSection, ...]:
    """Fail closed if any provider failed or returned no sections."""
    if result.status != FetchStatus.COMPLETE:
        details = "; ".join(
            f"{failure.provider} ({failure.reason}): {failure.detail}"
            for failure in result.failures
        )
        raise QuotaFetchError(
            f"Quota fetch {result.status.value}: {details or 'no quota data returned'}"
        )
    return result.sections


def sections_fingerprint(sections: Sequence[QuotaSection]) -> list[dict[str, object]]:
    """Extract comparable row percentages (and optional used_cents) for refresh checks."""
    items: list[dict[str, object]] = []
    for section in sections:
        for row in section.rows:
            entry: dict[str, object] = {
                "title": section.title,
                "label": row.label,
                "remaining_percent": row.remaining_percent,
            }
            if row.used_cents is not None:
                entry["used_cents"] = row.used_cents
            if row.min_delta_pct_floor is not None:
                entry["min_delta_pct"] = row.min_delta_pct_floor
            items.append(entry)
    return items


def _fetch_complete_sections(ctx: PageContext) -> tuple[QuotaSection, ...]:
    """Fetch all provider sections and fail closed on any missing or failed provider."""
    result = fetch_all_sections(
        agy_flag=ctx.agy_bin,
        codex_flag=ctx.codex_bin,
        timeout_seconds=ctx.provider_timeout_seconds,
    )
    return require_complete_sections(result)


def prepare_quota_page(ctx: PageContext) -> PageContext:
    """Fetch AI quota sections before BLE scanning so GATT connection stays short."""
    sections = _fetch_complete_sections(ctx)
    return replace(ctx, prefetched=sections)


def quota_fingerprint(ctx: PageContext) -> list[dict[str, object]]:
    """Extract comparable section/row percentages for change-triggered refresh."""
    sections = ctx.prefetched
    if sections is None:
        sections = _fetch_complete_sections(ctx)
    return sections_fingerprint(sections)  # type: ignore[arg-type]


def render_quota_page(ctx: PageContext) -> RenderedEpdImage:
    """Render the live Antigravity + Codex quota dashboard."""
    sections = ctx.prefetched
    if sections is None:
        sections = _fetch_complete_sections(ctx)
    snapshot = DashboardSnapshot(
        generated_at=ctx.now,
        sections=sections,  # type: ignore[arg-type]
        battery=ctx.battery,
        device_name=ctx.device_name,
        rssi=ctx.rssi,
    )
    return QuotaRenderer().render(snapshot)


register_page(
    PageDefinition(
        name="quota",
        aliases=("ai-quota",),
        description="Antigravity + Codex live AI quota dashboard",
        render_fn=render_quota_page,
        prepare_fn=prepare_quota_page,
        fingerprint_fn=quota_fingerprint,
    )
)
