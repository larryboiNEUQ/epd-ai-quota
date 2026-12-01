"""Cross-platform 400x300 Black/White/Red dashboard renderer and EPD bitmap packer."""

from __future__ import annotations

import glob
import io
import os
import sys
from pathlib import Path
from typing import Sequence

from PIL import Image, ImageDraw, ImageFont

from .lunar import format_lunar_date
from .models import BadgeStyle, BatteryReading, DashboardSnapshot, QuotaRow, QuotaSection, RenderedEpdImage

EPD_WIDTH = 400
EPD_HEIGHT = 300
BYTES_PER_ROW_PLANE = EPD_WIDTH // 8  # 50
PLANE_BYTE_COUNT = BYTES_PER_ROW_PLANE * EPD_HEIGHT  # 15,000

COLOR_BLACK = (0, 0, 0)
COLOR_WHITE = (255, 255, 255)
COLOR_RED = (255, 0, 0)

_WEEKDAYS_ZH: tuple[str, ...] = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def _discover_cjk_font_candidates() -> list[tuple[str, str]]:
    """Return ordered list of (path, style_hint) for CJK fonts on the current OS."""
    candidates: list[tuple[str, str]] = []

    if sys.platform == "darwin":
        for pattern in (
            "/System/Library/AssetsV2/com_apple_MobileAsset_Font7/*/AssetData/PingFang.ttc",
            "/System/Library/Fonts/PingFang.ttc",
        ):
            for match in sorted(glob.glob(pattern)):
                candidates.append((match, "pingfang"))
        candidates.extend([
            ("/System/Library/Fonts/STHeiti Medium.ttc", "bold"),
            ("/System/Library/Fonts/STHeiti Light.ttc", "regular"),
            ("/System/Library/Fonts/Hiragino Sans GB.ttc", "any"),
        ])
    elif sys.platform == "win32":
        windir = Path(os.environ.get("WINDIR", r"C:\Windows"))
        fonts_dir = windir / "Fonts"
        candidates.extend([
            (str(fonts_dir / "msyhbd.ttc"), "bold"),
            (str(fonts_dir / "msyh.ttc"), "regular"),
            (str(fonts_dir / "simhei.ttf"), "any"),
            (str(fonts_dir / "simsun.ttc"), "any"),
        ])
    else:
        known = [
            ("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", "bold"),
            ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", "regular"),
            ("/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc", "bold"),
            ("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc", "regular"),
            ("/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc", "bold"),
            ("/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc", "regular"),
            ("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc", "any"),
            ("/usr/share/fonts/wenquanyi/wqy-zenhei/wqy-zenhei.ttc", "any"),
        ]
        candidates.extend(known)
        for root_dir in ("/usr/share/fonts", "/usr/local/share/fonts"):
            if os.path.isdir(root_dir):
                for match in sorted(glob.glob(f"{root_dir}/**/*NotoSansCJK*", recursive=True)):
                    hint = "bold" if "bold" in match.lower() else "regular"
                    candidates.append((match, hint))
                for match in sorted(glob.glob(f"{root_dir}/**/*wqy*", recursive=True)):
                    candidates.append((match, "any"))

    return candidates


def _pick_pingfang_index(path: str, bold: bool) -> int:
    """Inspect PingFang.ttc face names so Semibold/Medium/Regular map accurately across macOS versions."""
    target_names = ("PingFang SC Semibold", "PingFang SC Medium") if bold else ("PingFang SC Regular", "PingFang SC Medium")
    for target in target_names:
        for idx in range(18):
            try:
                f = ImageFont.truetype(path, size=14, index=idx)
                family, style = f.getname()
                if f"{family} {style}" == target:
                    return idx
            except OSError:
                break
    return 0


class _FontBook:
    """Cached cross-platform CJK font loader."""

    def __init__(self) -> None:
        self._regular_spec: tuple[str, int] | None = None
        self._bold_spec: tuple[str, int] | None = None
        self._cache: dict[tuple[bool, int], ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}
        self._init_specs()

    def _init_specs(self) -> None:
        candidates = _discover_cjk_font_candidates()
        for path, hint in candidates:
            if not os.path.isfile(path):
                continue
            if hint == "pingfang":
                self._regular_spec = (path, _pick_pingfang_index(path, bold=False))
                self._bold_spec = (path, _pick_pingfang_index(path, bold=True))
                return
            if hint == "bold" and self._bold_spec is None:
                self._bold_spec = (path, 0)
            elif hint == "regular" and self._regular_spec is None:
                self._regular_spec = (path, 0)
            elif hint == "any":
                if self._regular_spec is None:
                    self._regular_spec = (path, 0)
                if self._bold_spec is None:
                    self._bold_spec = (path, 0)

        if self._regular_spec is None:
            self._regular_spec = self._bold_spec
        if self._bold_spec is None:
            self._bold_spec = self._regular_spec

    def get(self, size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
        key = (bold, size)
        if key in self._cache:
            return self._cache[key]

        spec = self._bold_spec if bold else self._regular_spec
        font: ImageFont.FreeTypeFont | ImageFont.ImageFont
        if spec is not None:
            try:
                font = ImageFont.truetype(spec[0], size=size, index=spec[1])
            except OSError:
                font = _load_default_font(size)
        else:
            font = _load_default_font(size)

        self._cache[key] = font
        return font


def _load_default_font(size: int) -> ImageFont.ImageFont:
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def format_header_date_weekday(dt: object) -> str:
    """Format e.g. '2026年12月1日 周二'."""
    weekday = _WEEKDAYS_ZH[dt.weekday()]  # type: ignore[attr-defined]
    return f"{dt.year}年{dt.month}月{dt.day}日 {weekday}"  # type: ignore[attr-defined]


def quantize_and_pack_bwr(
    image: Image.Image,
    dark_bg_mask: Image.Image | None = None,
) -> tuple[Image.Image, bytes, bytes]:
    """Quantize an RGB image strictly to Black/White/Red and pack EPD-nRF5 MSB-first planes.

    Polarity for EPD-nRF5 threeColor:
    - BW plane:  1 = white, 0 = black or red
    - Red plane: 0 = red,   1 = non-red (black or white)
    """
    rgb = image.convert("RGB")
    width, height = rgb.size
    if width != EPD_WIDTH or height != EPD_HEIGHT:
        raise ValueError(f"Expected {EPD_WIDTH}x{EPD_HEIGHT} image, got {width}x{height}")

    src = rgb.load()
    mask_px = dark_bg_mask.convert("L").load() if dark_bg_mask is not None else None

    out_img = Image.new("RGB", (width, height), COLOR_WHITE)
    out_px = out_img.load()

    bw = bytearray([0xFF] * PLANE_BYTE_COUNT)
    red = bytearray([0xFF] * PLANE_BYTE_COUNT)

    for y in range(height):
        row_byte_base = y * BYTES_PER_ROW_PLANE
        for x in range(width):
            r, g, b = src[x, y]
            on_dark_bg = mask_px is not None and mask_px[x, y] > 127

            if on_dark_bg:
                # On black/red pill backgrounds, preserve thin white strokes aggressively.
                is_white = min(r, g, b) >= 92
                is_red = (not is_white) and (r >= 130 and g < 120 and b < 120)
            else:
                # On white card/footer backgrounds, preserve thin dark and red strokes.
                is_red = r >= 130 and g < 155 and b < 155 and (r - max(g, b)) >= 35
                luma = (299 * r + 587 * g + 114 * b) // 1000
                is_white = (not is_red) and luma >= 175

            byte_index = row_byte_base + (x >> 3)
            bit_mask = 1 << (7 - (x & 7))

            if is_red:
                out_px[x, y] = COLOR_RED
                bw[byte_index] &= ~bit_mask
                red[byte_index] &= ~bit_mask
            elif is_white:
                out_px[x, y] = COLOR_WHITE
                bw[byte_index] |= bit_mask
                red[byte_index] |= bit_mask
            else:
                out_px[x, y] = COLOR_BLACK
                bw[byte_index] &= ~bit_mask
                red[byte_index] |= bit_mask

    return out_img, bytes(bw), bytes(red)


class EpdRenderer:
    """Renders a DashboardSnapshot to quantized 400x300 BWR bitmaps and PNG bytes."""

    def __init__(self) -> None:
        self._fonts = _FontBook()

    def render(self, snapshot: DashboardSnapshot) -> RenderedEpdImage:
        canvas = Image.new("RGB", (EPD_WIDTH, EPD_HEIGHT), COLOR_WHITE)
        dark_bg_mask = Image.new("L", (EPD_WIDTH, EPD_HEIGHT), 0)
        draw = ImageDraw.Draw(canvas)
        mask_draw = ImageDraw.Draw(dark_bg_mask)

        self._draw_header(draw, mask_draw, snapshot)
        self._draw_cards(draw, mask_draw, snapshot.sections)
        self._draw_footer(draw, snapshot)

        quantized, bw_bytes, red_bytes = quantize_and_pack_bwr(canvas, dark_bg_mask=dark_bg_mask)
        buf = io.BytesIO()
        quantized.save(buf, format="PNG")
        return RenderedEpdImage(
            width=EPD_WIDTH,
            height=EPD_HEIGHT,
            bw_bytes=bw_bytes,
            red_bytes=red_bytes,
            png_bytes=buf.getvalue(),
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

        # Right side: optional battery icon + text, plus lunar date + HH:mm
        lunar_str = format_lunar_date(dt.date())
        right_time = f"{lunar_str} {dt:%H:%M}"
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
        two_row_third = len(visible) >= 3 and len(visible[2].rows) >= 2
        if two_row_third:
            layout = [(39, 74), (118, 74), (197, 74)]
        else:
            layout = [(40, 79), (125, 79), (210, 59)]

        for idx, section in enumerate(visible):
            card_y, card_h = layout[idx]
            draw.rounded_rectangle(
                [card_x, card_y, card_x + card_w, card_y + card_h],
                radius=5,
                outline=COLOR_BLACK,
                width=2,
            )
            # Re-trace crisp 1.5px feel: Pillow width=2 is clean; let's check visual weight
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

            rows = list(section.rows[:2])
            if len(rows) == 1:
                row_y = card_y + (34 if card_h <= 62 else 41)
                self._draw_quota_row(draw, rows[0], card_x, card_w, row_y)
            else:
                row_step = 22 if card_h >= 78 else 21
                start_row_y = card_y + (31 if card_h >= 78 else 29)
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
        draw.text((8, 286), "来源: agy /usage · codex app-server", font=left_font, fill=COLOR_BLACK, anchor="lm")

        right_label = snapshot.device_name
        if snapshot.rssi is not None:
            right_label = f"{right_label} · {snapshot.rssi}dBm"
        right_font = self._fonts.get(11, bold=True)
        draw.text((EPD_WIDTH - 8, 286), right_label, font=right_font, fill=COLOR_RED, anchor="rm")
