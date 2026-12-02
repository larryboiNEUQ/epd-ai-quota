"""Domain models for epd-ai-quota."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum, IntEnum


class ImagePlane(str, Enum):
    """Target color plane in EPD-nRF5 three-color bitmaps."""

    BW = "bw"
    RED = "red"


class EpdProtocol(str, Enum):
    """EPD-nRF5 BLE packet header protocol versions."""

    LEGACY_V19 = "legacy_v19"
    RLE_V1A = "rle_v1a"

    def packet_header(self, plane: ImagePlane, is_first_chunk: bool) -> int:
        """Return the 1-byte EPD packet header after the 0x30 command prefix."""
        return _PACKET_HEADERS[(self, plane, is_first_chunk)]


_PACKET_HEADERS: dict[tuple[EpdProtocol, ImagePlane, bool], int] = {
    (EpdProtocol.LEGACY_V19, ImagePlane.BW, True): 0x0F,
    (EpdProtocol.LEGACY_V19, ImagePlane.BW, False): 0xFF,
    (EpdProtocol.LEGACY_V19, ImagePlane.RED, True): 0x00,
    (EpdProtocol.LEGACY_V19, ImagePlane.RED, False): 0xF0,
    (EpdProtocol.RLE_V1A, ImagePlane.BW, True): 0x02,
    (EpdProtocol.RLE_V1A, ImagePlane.BW, False): 0x00,
    (EpdProtocol.RLE_V1A, ImagePlane.RED, True): 0x03,
    (EpdProtocol.RLE_V1A, ImagePlane.RED, False): 0x01,
}


class UploadPhase(str, Enum):
    """BLE upload state machine phases."""

    SCANNING = "scanning"
    DISCOVERING_SERVICES = "discovering_services"
    WAITING_INIT_INFO = "waiting_init_info"
    SENDING_CHUNKS = "sending_chunks"
    WAITING_REFRESH_ACK = "waiting_refresh_ack"
    WAITING_DISPLAY_BUSY = "waiting_display_busy"
    DONE = "done"


class BadgeStyle(str, Enum):
    """Visual pill style for card headers."""

    BLACK = "black"
    RED = "red"


class FetchStatus(str, Enum):
    """Outcome status of fetching quota sections across providers."""

    COMPLETE = "complete"
    PARTIAL = "partial"
    FAILED = "failed"


@dataclass(frozen=True)
class QuotaRow:
    """Single quota window row rendered inside a provider card."""

    label: str
    remaining_percent: int
    reset_text: str
    used_cents: int | None = None
    min_delta_pct_floor: int | None = None

    def __post_init__(self) -> None:
        clamped = max(0, min(100, int(self.remaining_percent)))
        object.__setattr__(self, "remaining_percent", clamped)
        if self.used_cents is not None:
            if isinstance(self.used_cents, bool):
                raise ValueError("used_cents must be an integer or None")
            object.__setattr__(self, "used_cents", int(self.used_cents))
        if self.min_delta_pct_floor is not None:
            if (
                isinstance(self.min_delta_pct_floor, bool)
                or not isinstance(self.min_delta_pct_floor, int)
                or self.min_delta_pct_floor < 0
            ):
                raise ValueError("min_delta_pct_floor must be a non-negative integer or None")


class QuotaFetchError(RuntimeError):
    """Raised when a quota provider is missing, fails, or returns invalid data."""

    def __init__(self, message: str, *, reason: str = "provider-error") -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class QuotaSection:
    """Provider card section containing a badge, title, and quota rows."""

    title: str
    rows: tuple[QuotaRow, ...]
    badge: str = "AGY"
    badge_style: BadgeStyle = BadgeStyle.BLACK
    subtitle: str | None = None


@dataclass(frozen=True)
class ProviderFailure:
    """Failure details recorded when a quota provider cannot supply valid data."""

    provider: str
    reason: str
    detail: str


@dataclass(frozen=True)
class QuotaFetchResult:
    """Aggregated quota sections and per-provider failures from a fetch run."""

    sections: tuple[QuotaSection, ...]
    failures: tuple[ProviderFailure, ...] = ()

    @property
    def status(self) -> FetchStatus:
        """Return COMPLETE when all providers succeeded, PARTIAL if some succeeded, else FAILED."""
        if not self.failures:
            return FetchStatus.COMPLETE
        if self.sections:
            return FetchStatus.PARTIAL
        return FetchStatus.FAILED


class BatteryKind(str, Enum):
    """Supported battery reading representations."""

    PERCENT = "percent"
    VOLTAGE = "voltage"
    LABEL = "label"


@dataclass(frozen=True)
class BatteryReading:
    """Typed battery reading from BLE 2A19 or CLI --battery."""

    kind: BatteryKind
    percent: int | None = None
    volts: float | None = None
    label: str | None = None

    @classmethod
    def from_percent(cls, pct: int) -> BatteryReading:
        return cls(kind=BatteryKind.PERCENT, percent=max(0, min(100, int(pct))))

    @classmethod
    def from_voltage(cls, volts: float) -> BatteryReading:
        return cls(kind=BatteryKind.VOLTAGE, volts=float(volts))

    @classmethod
    def from_label(cls, text: str) -> BatteryReading:
        return cls(kind=BatteryKind.LABEL, label=text.strip())

    @classmethod
    def parse(cls, raw: str) -> BatteryReading | None:
        trimmed = raw.strip()
        if not trimmed:
            return None
        if trimmed.endswith("%"):
            num_str = trimmed[:-1].strip()
            try:
                return cls.from_percent(int(num_str))
            except ValueError:
                return cls.from_label(trimmed)
        if trimmed.lower().endswith("v"):
            num_str = trimmed[:-1].strip()
            try:
                return cls.from_voltage(float(num_str))
            except ValueError:
                return cls.from_label(trimmed)
        return cls.from_label(trimmed)

    @property
    def display_text(self) -> str:
        if self.kind == BatteryKind.PERCENT and self.percent is not None:
            return f"{self.percent}%"
        if self.kind == BatteryKind.VOLTAGE and self.volts is not None:
            rounded_tenth = round(self.volts, 1)
            if abs(self.volts - rounded_tenth) < 0.005:
                return f"{self.volts:.1f}V"
            return f"{self.volts:.2f}V"
        return self.label or ""

    @property
    def fill_ratio(self) -> float:
        if self.kind == BatteryKind.PERCENT and self.percent is not None:
            return max(0.0, min(1.0, self.percent / 100.0))
        if self.kind == BatteryKind.VOLTAGE and self.volts is not None:
            return max(0.0, min(1.0, (self.volts - 2.3) / 0.7))
        return 0.85

    @property
    def is_low(self) -> bool:
        if self.kind == BatteryKind.PERCENT and self.percent is not None:
            return self.percent <= 20
        if self.kind == BatteryKind.VOLTAGE and self.volts is not None:
            return self.volts <= 2.45
        return False


@dataclass(frozen=True)
class DashboardSnapshot:
    """Complete immutable state needed to render the 400x300 EPD dashboard."""

    generated_at: datetime
    sections: tuple[QuotaSection, ...]
    battery: BatteryReading | None = None
    device_name: str = "NRF_EPD_7836"
    rssi: int | None = None
    footer_source: str = "来源: agy /usage · codex app-server"


@dataclass(frozen=True)
class RenderedEpdImage:
    """Quantized 400x300 BWR image planes and PNG preview bytes."""

    width: int
    height: int
    bw_bytes: bytes
    red_bytes: bytes
    png_bytes: bytes


class FirmwareDisplayMode(IntEnum):
    """EPD-nRF5 built-in display modes sent with 0x20 SET_TIME."""

    PICTURE = 0
    CALENDAR = 1
    CLOCK = 2


class ImageFit(str, Enum):
    """Resize and crop mode for static images on 400x300 EPD."""

    COVER = "cover"
    CONTAIN = "contain"


@dataclass(frozen=True)
class DynamicPageTarget:
    """Render a registered dynamic page from PageContext."""

    page_name: str = "quota"
    battery: BatteryReading | None = None
    agy_bin: str | None = None
    codex_bin: str | None = None


@dataclass(frozen=True)
class StaticImageTarget:
    """Render a local image file to 400x300 BWR."""

    image_path: str
    dither: bool = True
    fit: ImageFit = ImageFit.COVER
    contrast: float = 1.1


@dataclass(frozen=True)
class FirmwareModeTarget:
    """Switch EPD-nRF5 firmware to a built-in display mode via 0x20 SET_TIME."""

    mode: FirmwareDisplayMode


DisplayTarget = DynamicPageTarget | StaticImageTarget | FirmwareModeTarget


@dataclass(frozen=True)
class RefreshPolicy:
    """Thresholds controlling change-triggered BLE screen refreshes."""

    min_delta_pct: int = 3
    max_stale_seconds: int = 0
    min_delta_cents: int = 0

    def __post_init__(self) -> None:
        if isinstance(self.min_delta_pct, bool) or self.min_delta_pct < 0:
            raise ValueError("min_delta_pct must be a non-negative integer")
        if isinstance(self.max_stale_seconds, bool) or self.max_stale_seconds < 0:
            raise ValueError("max_stale_seconds must be a non-negative integer")
        if (
            isinstance(self.min_delta_cents, bool)
            or not isinstance(self.min_delta_cents, int)
            or self.min_delta_cents < 0
        ):
            raise ValueError("min_delta_cents must be a non-negative integer")


@dataclass(frozen=True)
class RefreshDecision:
    """Result of evaluating whether the physical EPD screen should be refreshed."""

    should_refresh: bool
    reason: str


@dataclass(frozen=True)
class RefreshState:
    """Persisted last-known state of what is currently displayed on an EPD device."""

    device: str
    target: str
    updated_at: float
    date_key: str
    items: list[dict[str, object]] = field(default_factory=list)
    content_hash: str | None = None


@dataclass(frozen=True)
class CliOptions:
    """Validated CLI configuration."""

    target: DisplayTarget = field(default_factory=DynamicPageTarget)
    device_name: str = "NRF_EPD_7836"
    preview_path: str | None = None
    preview_only: bool = False
    config_path: str | None = None
    timeout_seconds: int = 30
    provider_timeout_seconds: int | None = None
    list_pages: bool = False
    if_changed: bool = False
    force: bool = False
    refresh_policy: RefreshPolicy = field(default_factory=RefreshPolicy)
    state_file: str | None = None
