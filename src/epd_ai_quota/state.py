"""Persistent per-device screen state and change-triggered refresh decisions."""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from .models import RefreshDecision, RefreshPolicy, RefreshState

_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _safe_slug(value: str) -> str:
    cleaned = _SAFE_TOKEN_RE.sub("_", value.strip()).strip("._")
    return cleaned or "default"


def default_state_path(device_name: str) -> Path:
    """Return the portable per-device state JSON path (~/.cache/epd-ai-quota/<device>.json)."""
    return Path.home() / ".cache" / "epd-ai-quota" / f"{_safe_slug(device_name)}.json"


def _parse_items(raw_items: object) -> list[dict[str, object]] | None:
    if raw_items is None:
        return []
    if not isinstance(raw_items, list):
        return None
    parsed: list[dict[str, object]] = []
    for entry in raw_items:
        if not isinstance(entry, dict):
            return None
        title = entry.get("title")
        label = entry.get("label")
        pct = entry.get("remaining_percent")
        if (
            not isinstance(title, str)
            or not isinstance(label, str)
            or isinstance(pct, bool)
            or not isinstance(pct, int)
        ):
            return None
        item: dict[str, object] = {"title": title, "label": label, "remaining_percent": pct}
        if "used_cents" in entry and entry["used_cents"] is not None:
            used_cents = entry["used_cents"]
            if isinstance(used_cents, bool) or not isinstance(used_cents, int) or used_cents < 0:
                return None
            item["used_cents"] = used_cents
        if "min_delta_pct" in entry and entry["min_delta_pct"] is not None:
            min_delta_pct = entry["min_delta_pct"]
            if isinstance(min_delta_pct, bool) or not isinstance(min_delta_pct, int) or min_delta_pct < 0:
                return None
            item["min_delta_pct"] = min_delta_pct
        parsed.append(item)
    return parsed


def load_refresh_state(path: Path) -> RefreshState | None:
    """Load and validate persisted screen state; return None if missing or malformed."""
    if not path.is_file():
        return None
    try:
        raw_text = path.read_text(encoding="utf-8")
        data = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None

    if not isinstance(data, dict):
        return None

    device = data.get("device")
    target = data.get("target")
    updated_at = data.get("updated_at")
    date_key = data.get("date_key")
    content_hash = data.get("hash")
    if content_hash is None and "content_hash" in data:
        content_hash = data.get("content_hash")

    if (
        not isinstance(device, str)
        or not device
        or not isinstance(target, str)
        or not target
        or isinstance(updated_at, bool)
        or not isinstance(updated_at, (int, float))
        or not isinstance(date_key, str)
        or not date_key
    ):
        return None

    if content_hash is not None and not isinstance(content_hash, str):
        return None

    items = _parse_items(data.get("items"))
    if items is None:
        return None

    return RefreshState(
        device=device,
        target=target,
        updated_at=float(updated_at),
        date_key=date_key,
        items=items,
        content_hash=content_hash,
    )


def write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    """Atomically write JSON payload via same-directory temp file + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            tmp_file.write(encoded)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def save_refresh_state(path: Path, state: RefreshState) -> None:
    """Atomically write persisted screen state via same-directory temp file + os.replace."""
    payload = {
        "device": state.device,
        "target": state.target,
        "updated_at": state.updated_at,
        "date_key": state.date_key,
        "items": state.items,
        "hash": state.content_hash,
    }
    write_json_atomic(path, payload)


def _item_structure(items: list[dict[str, object]]) -> list[tuple[str, str]]:
    return [(str(item.get("title", "")), str(item.get("label", ""))) for item in items]


def _item_percent(item: dict[str, object]) -> int:
    raw = item.get("remaining_percent")
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError(f"Invalid remaining_percent in fingerprint item: {raw!r}")
    return raw


def _item_used_cents(item: dict[str, object]) -> int | None:
    if "used_cents" not in item or item["used_cents"] is None:
        return None
    raw = item["used_cents"]
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise ValueError(f"Invalid used_cents in fingerprint item: {raw!r}")
    return raw


def _item_min_delta_pct(item: dict[str, object]) -> int:
    if "min_delta_pct" not in item or item["min_delta_pct"] is None:
        return 0
    raw = item["min_delta_pct"]
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise ValueError(f"Invalid min_delta_pct in fingerprint item: {raw!r}")
    return raw


def evaluate_quota_refresh(
    prev: RefreshState | None,
    current_items: list[dict[str, object]],
    now: datetime,
    policy: RefreshPolicy,
    low_threshold: int = 30,
    target: str = "page:quota",
) -> RefreshDecision:
    """Decide whether a quota page should trigger BLE upload and screen refresh."""
    if prev is None:
        return RefreshDecision(True, "initial")
    if prev.target != target:
        return RefreshDecision(True, "target-changed")
    if prev.date_key != now.date().isoformat():
        return RefreshDecision(True, "new-day")
    if policy.max_stale_seconds > 0 and (now.timestamp() - prev.updated_at) >= policy.max_stale_seconds:
        return RefreshDecision(True, "max-age")
    if _item_structure(prev.items) != _item_structure(current_items):
        return RefreshDecision(True, "structure-changed")

    try:
        row_tuples: list[tuple[int, int, int]] = []
        cents_pairs: list[tuple[int, int]] = []
        for p, c in zip(prev.items, current_items, strict=True):
            prev_pct = _item_percent(p)
            curr_pct = _item_percent(c)
            curr_min_delta = _item_min_delta_pct(c)
            row_min_delta = 0 if policy.min_delta_pct == 0 else max(policy.min_delta_pct, curr_min_delta)
            row_tuples.append((prev_pct, curr_pct, row_min_delta))

            prev_cents = _item_used_cents(p)
            curr_cents = _item_used_cents(c)
            if prev_cents is not None and curr_cents is not None:
                cents_pairs.append((prev_cents, curr_cents))
    except ValueError:
        return RefreshDecision(True, "structure-changed")

    if any(
        (curr_pct - prev_pct) >= row_min_delta or (curr_pct == 100 and prev_pct < 100)
        for prev_pct, curr_pct, row_min_delta in row_tuples
    ) or any(
        (curr_cents == 0 and prev_cents > 0) or (prev_cents - curr_cents) >= 100
        for prev_cents, curr_cents in cents_pairs
    ):
        return RefreshDecision(True, "quota-reset")
    if any(
        ((prev_pct <= low_threshold) != (curr_pct <= low_threshold)) or (curr_pct == 0 and prev_pct > 0)
        for prev_pct, curr_pct, _ in row_tuples
    ):
        return RefreshDecision(True, "threshold-crossed")
    if any(abs(curr_pct - prev_pct) >= row_min_delta for prev_pct, curr_pct, row_min_delta in row_tuples):
        return RefreshDecision(True, "delta")
    if policy.min_delta_cents > 0 and any(
        abs(curr_cents - prev_cents) >= policy.min_delta_cents for prev_cents, curr_cents in cents_pairs
    ):
        return RefreshDecision(True, "spend-delta")

    return RefreshDecision(False, "unchanged")


def evaluate_hash_refresh(
    prev: RefreshState | None,
    content_hash: str,
    now: datetime,
    policy: RefreshPolicy,
    target: str = "image",
) -> RefreshDecision:
    """Decide whether a hash-tracked target (e.g. static image) should trigger BLE upload."""
    del now, policy  # Static wallpapers should not re-flash solely due to age/day rollover.
    if prev is None:
        return RefreshDecision(True, "initial")
    if prev.target != target:
        return RefreshDecision(True, "target-changed")
    if prev.content_hash != content_hash:
        return RefreshDecision(True, "content-changed")
    return RefreshDecision(False, "unchanged")
