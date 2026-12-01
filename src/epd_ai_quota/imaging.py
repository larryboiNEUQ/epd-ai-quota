"""Shared 400x300 BWR imaging primitives, font discovery, dithering, and plane packing."""

from __future__ import annotations

import glob
import io
import os
import sys
from pathlib import Path

from PIL import Image, ImageEnhance, ImageFont, ImageOps

from .models import ImageFit, RenderedEpdImage

EPD_WIDTH = 400
EPD_HEIGHT = 300
BYTES_PER_ROW_PLANE = EPD_WIDTH // 8  # 50
PLANE_BYTE_COUNT = BYTES_PER_ROW_PLANE * EPD_HEIGHT  # 15,000

COLOR_BLACK = (0, 0, 0)
COLOR_WHITE = (255, 255, 255)
COLOR_RED = (255, 0, 0)

# Precomputed sRGB -> linear LUT and Lab cube-root LUT for fast pure-Python dithering.
_SRGB_TO_LINEAR: tuple[float, ...] = tuple(
    ((c / 255.0) / 12.92) if c <= 10 else (((c / 255.0) + 0.055) / 1.055) ** 2.4
    for c in range(256)
)
_CBRT_SCALE = 4096
_LAB_CBRT_LUT: tuple[float, ...] = tuple(
    ((i / _CBRT_SCALE) ** (1.0 / 3.0))
    if (i / _CBRT_SCALE) > 0.008856
    else (7.787 * (i / _CBRT_SCALE) + 16.0 / 116.0)
    for i in range(_CBRT_SCALE + 1)
)


def _rgb_to_lab(r: int, g: int, b: int) -> tuple[float, float, float]:
    rl = _SRGB_TO_LINEAR[r]
    gl = _SRGB_TO_LINEAR[g]
    bl = _SRGB_TO_LINEAR[b]
    vx = 0.43395314 * rl + 0.37620975 * gl + 0.18984029 * bl
    vy = 0.2126729 * rl + 0.7151522 * gl + 0.0721750 * bl
    vz = 0.01775667 * rl + 0.10946796 * gl + 0.87277546 * bl
    ix = min(_CBRT_SCALE, max(0, int(vx * _CBRT_SCALE + 0.5)))
    iy = min(_CBRT_SCALE, max(0, int(vy * _CBRT_SCALE + 0.5)))
    iz = min(_CBRT_SCALE, max(0, int(vz * _CBRT_SCALE + 0.5)))
    fx = _LAB_CBRT_LUT[ix]
    fy = _LAB_CBRT_LUT[iy]
    fz = _LAB_CBRT_LUT[iz]
    return (116.0 * fy - 16.0, 500.0 * (fx - fy), 200.0 * (fy - fz))


_PALETTE_LAB_BLACK = _rgb_to_lab(*COLOR_BLACK)
_PALETTE_LAB_WHITE = _rgb_to_lab(*COLOR_WHITE)
_PALETTE_LAB_RED = _rgb_to_lab(*COLOR_RED)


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
    target_names = (
        ("PingFang SC Semibold", "PingFang SC Medium")
        if bold
        else ("PingFang SC Regular", "PingFang SC Medium")
    )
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


def _load_default_font(size: int) -> ImageFont.ImageFont:
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


class FontBook:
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


def image_to_png_bytes(image: Image.Image) -> bytes:
    """Encode an image as PNG bytes."""
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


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


def dither_bwr_lab_floyd_steinberg(image: Image.Image) -> tuple[Image.Image, bytes, bytes]:
    """Dither a 400x300 image to BWR using CIE Lab distance and Floyd-Steinberg error diffusion."""
    rgb = image.convert("RGB")
    width, height = rgb.size
    if width != EPD_WIDTH or height != EPD_HEIGHT:
        raise ValueError(f"Expected {EPD_WIDTH}x{EPD_HEIGHT} image, got {width}x{height}")

    raw = rgb.tobytes()
    br = [float(raw[idx]) for idx in range(0, len(raw), 3)]
    bg = [float(raw[idx]) for idx in range(1, len(raw), 3)]
    bb = [float(raw[idx]) for idx in range(2, len(raw), 3)]

    out_rgb = bytearray(width * height * 3)
    bw = bytearray([0xFF] * PLANE_BYTE_COUNT)
    red = bytearray([0xFF] * PLANE_BYTE_COUNT)

    lin = _SRGB_TO_LINEAR
    cbrt_lut = _LAB_CBRT_LUT
    cbrt_scale = _CBRT_SCALE
    p0_L, p0_a, p0_b = _PALETTE_LAB_BLACK
    p1_L, p1_a, p1_b = _PALETTE_LAB_WHITE
    p2_L, p2_a, p2_b = _PALETTE_LAB_RED

    for y in range(height):
        row = y * width
        row_byte_base = y * BYTES_PER_ROW_PLANE
        for x in range(width):
            i = row + x
            # Clamp accumulated error to [0, 255] so out-of-gamut blues/greens cannot bleed across rows.
            r = br[i]
            g = bg[i]
            b = bb[i]
            r = 0.0 if r < 0.0 else (255.0 if r > 255.0 else r)
            g = 0.0 if g < 0.0 else (255.0 if g > 255.0 else g)
            b = 0.0 if b < 0.0 else (255.0 if b > 255.0 else b)

            rl = lin[int(r + 0.5)]
            gl = lin[int(g + 0.5)]
            bl = lin[int(b + 0.5)]
            vx = 0.43395314 * rl + 0.37620975 * gl + 0.18984029 * bl
            vy = 0.2126729 * rl + 0.7151522 * gl + 0.0721750 * bl
            vz = 0.01775667 * rl + 0.10946796 * gl + 0.87277546 * bl

            ix = int(vx * cbrt_scale + 0.5)
            iy = int(vy * cbrt_scale + 0.5)
            iz = int(vz * cbrt_scale + 0.5)
            fx = cbrt_lut[cbrt_scale if ix > cbrt_scale else (0 if ix < 0 else ix)]
            fy = cbrt_lut[cbrt_scale if iy > cbrt_scale else (0 if iy < 0 else iy)]
            fz = cbrt_lut[cbrt_scale if iz > cbrt_scale else (0 if iz < 0 else iz)]

            L = 116.0 * fy - 16.0
            a = 500.0 * (fx - fy)
            lb = 200.0 * (fy - fz)

            d0 = (L - p0_L) * (L - p0_L) + (a - p0_a) * (a - p0_a) + (lb - p0_b) * (lb - p0_b)
            d1 = (L - p1_L) * (L - p1_L) + (a - p1_a) * (a - p1_a) + (lb - p1_b) * (lb - p1_b)
            d2 = (L - p2_L) * (L - p2_L) + (a - p2_a) * (a - p2_a) + (lb - p2_b) * (lb - p2_b)

            byte_index = row_byte_base + (x >> 3)
            bit_mask = 1 << (7 - (x & 7))

            if d0 <= d1 and d0 <= d2:
                nr, ng, nb = 0, 0, 0
                bw[byte_index] &= ~bit_mask
            elif d1 <= d2:
                nr, ng, nb = 255, 255, 255
            else:
                nr, ng, nb = 255, 0, 0
                bw[byte_index] &= ~bit_mask
                red[byte_index] &= ~bit_mask

            out_off = i * 3
            out_rgb[out_off] = nr
            out_rgb[out_off + 1] = ng
            out_rgb[out_off + 2] = nb

            er = r - nr
            eg = g - ng
            eb = b - nb

            if x + 1 < width:
                j = i + 1
                br[j] += er * 0.4375
                bg[j] += eg * 0.4375
                bb[j] += eb * 0.4375
            if y + 1 < height:
                ni = i + width
                if x > 0:
                    j = ni - 1
                    br[j] += er * 0.1875
                    bg[j] += eg * 0.1875
                    bb[j] += eb * 0.1875
                br[ni] += er * 0.3125
                bg[ni] += eg * 0.3125
                bb[ni] += eb * 0.3125
                if x + 1 < width:
                    j = ni + 1
                    br[j] += er * 0.0625
                    bg[j] += eg * 0.0625
                    bb[j] += eb * 0.0625

    out_img = Image.frombytes("RGB", (width, height), bytes(out_rgb))
    return out_img, bytes(bw), bytes(red)


def fit_image_to_epd(image: Image.Image, fit: ImageFit) -> Image.Image:
    """Resize and crop or pad an RGB image to 400x300."""
    target = (EPD_WIDTH, EPD_HEIGHT)
    if fit == ImageFit.COVER:
        return ImageOps.fit(image, target, method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))
    return ImageOps.pad(image, target, method=Image.Resampling.LANCZOS, color=COLOR_WHITE, centering=(0.5, 0.5))


def render_static_image(
    image_path: str | Path,
    dither: bool = True,
    fit: ImageFit = ImageFit.COVER,
    contrast: float = 1.1,
) -> RenderedEpdImage:
    """Load a static image, fit to 400x300, enhance contrast, and quantize/dither to BWR."""
    resolved = Path(image_path).expanduser()
    with Image.open(resolved) as src:
        img = ImageOps.exif_transpose(src).convert("RGB")

    fitted = fit_image_to_epd(img, fit)
    if contrast != 1.0:
        fitted = ImageEnhance.Contrast(fitted).enhance(contrast)

    if dither:
        quantized, bw_bytes, red_bytes = dither_bwr_lab_floyd_steinberg(fitted)
    else:
        quantized, bw_bytes, red_bytes = quantize_and_pack_bwr(fitted)

    return RenderedEpdImage(
        width=EPD_WIDTH,
        height=EPD_HEIGHT,
        bw_bytes=bw_bytes,
        red_bytes=red_bytes,
        png_bytes=image_to_png_bytes(quantized),
    )
