"""Local TOML configuration loader for multi-machine defaults."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

from .models import BatteryReading

DEFAULT_CONFIG_REL = Path(".config") / "epd-ai-quota" / "config.toml"
_SUPPORTED_KEYS = frozenset({"device", "default_page", "timeout", "agy_bin", "codex_bin", "battery"})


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

    timeout: int | None = None
    if "timeout" in data:
        raw_timeout = data["timeout"]
        if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, int) or raw_timeout <= 0:
            raise ConfigError(f"{resolved}: 'timeout' must be a positive integer")
        timeout = raw_timeout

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
    )
