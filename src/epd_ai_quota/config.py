"""Local TOML configuration loader for multi-machine defaults."""

from __future__ import annotations

import math
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .models import BatteryReading

DEFAULT_CONFIG_REL = Path(".config") / "epd-ai-quota" / "config.toml"
_SUPPORTED_KEYS = frozenset({
    "device",
    "default_page",
    "timeout",
    "agy_bin",
    "codex_bin",
    "battery",
    "if_changed",
    "min_delta",
    "min_delta_dollars",
    "max_age",
})


class ConfigError(RuntimeError):
    """Raised when a user-provided or malformed config file cannot be loaded."""


@dataclass(frozen=True)
class AppConfig:
    """Parsed machine-local configuration defaults."""

    device: str | None = None
    default_page: str | None = None
    timeout: int | None = None
    agy_bin: str | None = None
    codex_bin: str | None = None
    battery: BatteryReading | None = None
    if_changed: bool | None = None
    min_delta: int | None = None
    min_delta_dollars: float | None = None
    max_age: int | None = None


def default_config_path() -> Path:
    """Return the default user config path (~/.config/epd-ai-quota/config.toml)."""
    return Path.home() / DEFAULT_CONFIG_REL


def _optional_str(data: dict[str, object], key: str, path: Path) -> str | None:
    if key not in data:
        return None
    value = data[key]
    if not isinstance(value, str):
        raise ConfigError(f"{path}: '{key}' must be a string")
    trimmed = value.strip()
    return trimmed or None


def _optional_bool(data: dict[str, object], key: str, path: Path) -> bool | None:
    if key not in data:
        return None
    value = data[key]
    if not isinstance(value, bool):
        raise ConfigError(f"{path}: '{key}' must be a boolean")
    return value


def _optional_int(data: dict[str, object], key: str, path: Path, *, min_value: int) -> int | None:
    if key not in data:
        return None
    value = data[key]
    if isinstance(value, bool) or not isinstance(value, int) or value < min_value:
        kind = "a positive integer" if min_value == 1 else f"an integer >= {min_value}"
        raise ConfigError(f"{path}: '{key}' must be {kind}")
    return value


def _optional_non_negative_float(data: dict[str, object], key: str, path: Path) -> float | None:
    if key not in data:
        return None
    value = data[key]
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or float(value) < 0.0
    ):
        raise ConfigError(f"{path}: '{key}' must be a finite number >= 0")
    return float(value)


def load_config(config_path: str | Path | None = None) -> AppConfig:
    """Load optional TOML config from explicit path or ~/.config/epd-ai-quota/config.toml."""
    if config_path is not None:
        resolved = Path(config_path).expanduser()
        if not resolved.is_file():
            raise ConfigError(f"Config file not found: {resolved}")
    else:
        resolved = default_config_path()
        if not resolved.is_file():
            return AppConfig()

    try:
        raw_text = resolved.read_text(encoding="utf-8")
        data = tomllib.loads(raw_text)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Failed to read config {resolved}: {exc}") from exc

    unknown = sorted(set(data.keys()) - _SUPPORTED_KEYS)
    if unknown:
        raise ConfigError(f"{resolved}: unknown config key(s): {', '.join(unknown)}")

    timeout = _optional_int(data, "timeout", resolved, min_value=1)
    if_changed = _optional_bool(data, "if_changed", resolved)
    min_delta = _optional_int(data, "min_delta", resolved, min_value=0)
    min_delta_dollars = _optional_non_negative_float(data, "min_delta_dollars", resolved)
    max_age = _optional_int(data, "max_age", resolved, min_value=0)

    battery: BatteryReading | None = None
    battery_str = _optional_str(data, "battery", resolved)
    if battery_str is not None:
        battery = BatteryReading.parse(battery_str)

    return AppConfig(
        device=_optional_str(data, "device", resolved),
        default_page=_optional_str(data, "default_page", resolved),
        timeout=timeout,
        agy_bin=_optional_str(data, "agy_bin", resolved),
        codex_bin=_optional_str(data, "codex_bin", resolved),
        battery=battery,
        if_changed=if_changed,
        min_delta=min_delta,
        min_delta_dollars=min_delta_dollars,
        max_age=max_age,
    )
