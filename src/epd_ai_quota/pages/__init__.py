"""Extensible dynamic page registry for 400x300 EPD pages."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from ..models import BatteryReading, RenderedEpdImage


@dataclass(frozen=True)
class PageContext:
    """Runtime inputs passed to a dynamic page renderer."""

    now: datetime
    device_name: str = "NRF_EPD_7836"
    rssi: int | None = None
    battery: BatteryReading | None = None
    agy_bin: str | None = None
    codex_bin: str | None = None
    timeout_seconds: int = 30
    provider_timeout_seconds: int | None = None
    prefetched: object | None = None


PageRenderFn = Callable[[PageContext], RenderedEpdImage]
PagePrepareFn = Callable[[PageContext], PageContext]
PageFingerprintFn = Callable[[PageContext], list[dict[str, object]]]


@dataclass(frozen=True)
class PageDefinition:
    """Registered dynamic page metadata and render callback."""

    name: str
    aliases: tuple[str, ...]
    description: str
    render_fn: PageRenderFn
    prepare_fn: PagePrepareFn | None = None
    fingerprint_fn: PageFingerprintFn | None = None


PAGE_REGISTRY: dict[str, PageDefinition] = {}
_CANONICAL_PAGES: list[PageDefinition] = []


def register_page(definition: PageDefinition) -> PageDefinition:
    """Register a dynamic page under its canonical name and aliases."""
    key = definition.name.strip().lower()
    if key in PAGE_REGISTRY:
        return PAGE_REGISTRY[key]
    _CANONICAL_PAGES.append(definition)
    PAGE_REGISTRY[key] = definition
    for alias in definition.aliases:
        PAGE_REGISTRY[alias.strip().lower()] = definition
    return definition


def resolve_page(name: str) -> PageDefinition:
    """Look up a registered page by canonical name or alias."""
    key = name.strip().lower()
    if key not in PAGE_REGISTRY:
        available = ", ".join(p.name for p in _CANONICAL_PAGES)
        raise ValueError(f"Unknown page {name!r}. Available pages: {available}")
    return PAGE_REGISTRY[key]


def list_pages() -> tuple[PageDefinition, ...]:
    """Return unique registered pages in registration order."""
    return tuple(_CANONICAL_PAGES)


from . import quota as _quota_page  # noqa: E402, F401
from . import work as _work_page  # noqa: E402, F401
