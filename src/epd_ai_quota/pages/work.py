"""Dynamic 'work' page rendering AGY Gemini + Cursor Enterprise + Codex quotas."""

from __future__ import annotations

from dataclasses import replace

from ..fetcher import fetch_work_sections
from ..models import DashboardSnapshot, QuotaSection, RenderedEpdImage
from . import PageContext, PageDefinition, register_page
from .quota import QuotaRenderer, require_complete_sections, sections_fingerprint

WORK_FOOTER_SOURCE = "来源: agy · cursor · codex"


def _fetch_complete_work_sections(ctx: PageContext) -> tuple[QuotaSection, ...]:
    """Fetch AGY Gemini, Cursor Enterprise, and Codex sections and fail closed on error."""
    result = fetch_work_sections(
        agy_flag=ctx.agy_bin,
        codex_flag=ctx.codex_bin,
        timeout_seconds=ctx.provider_timeout_seconds,
    )
    return require_complete_sections(result)


def prepare_work_page(ctx: PageContext) -> PageContext:
    """Fetch work quota sections before BLE scanning so GATT connection stays short."""
    sections = _fetch_complete_work_sections(ctx)
    return replace(ctx, prefetched=sections)


def work_fingerprint(ctx: PageContext) -> list[dict[str, object]]:
    """Extract comparable row percentages and used_cents for change-triggered refresh."""
    sections = ctx.prefetched
    if sections is None:
        sections = _fetch_complete_work_sections(ctx)
    return sections_fingerprint(sections)  # type: ignore[arg-type]


def render_work_page(ctx: PageContext) -> RenderedEpdImage:
    """Render the live AGY Gemini + Cursor Enterprise + Codex work dashboard."""
    sections = ctx.prefetched
    if sections is None:
        sections = _fetch_complete_work_sections(ctx)
    snapshot = DashboardSnapshot(
        generated_at=ctx.now,
        sections=sections,  # type: ignore[arg-type]
        battery=ctx.battery,
        device_name=ctx.device_name,
        rssi=ctx.rssi,
        footer_source=WORK_FOOTER_SOURCE,
    )
    return QuotaRenderer().render(snapshot)


register_page(
    PageDefinition(
        name="work",
        aliases=("cursor", "work-quota"),
        description="AGY Gemini + Cursor Enterprise + Codex work dashboard",
        render_fn=render_work_page,
        prepare_fn=prepare_work_page,
        fingerprint_fn=work_fingerprint,
    )
)
