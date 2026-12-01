"""Cross-platform BLE uploader for EPD-nRF5 displays using bleak."""

from __future__ import annotations

import asyncio
import re
import struct
import sys
from collections.abc import Callable
from datetime import datetime, timedelta

from bleak import BleakClient, BleakScanner
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData

from .models import (
    BatteryReading,
    EpdProtocol,
    FirmwareDisplayMode,
    ImagePlane,
    RenderedEpdImage,
    UploadPhase,
)

EPD_SERVICE_UUID = "62750001-d828-918d-fb46-b6c11c675aec"
EPD_CONTROL_CHAR_UUID = "62750002-d828-918d-fb46-b6c11c675aec"
EPD_VERSION_CHAR_UUID = "62750003-d828-918d-fb46-b6c11c675aec"
BATTERY_SERVICE_UUID = "0000180f-0000-1000-8000-00805f9b34fb"
BATTERY_LEVEL_CHAR_UUID = "00002a19-0000-1000-8000-00805f9b34fb"

REFRESH_SETTLE_SECONDS = 18.0
INTERLEAVED_ACK_INTERVAL = 24

_MTU_RE = re.compile(r"^mtu=(\d+)")


class BleUploadError(RuntimeError):
    """Raised when scanning, connecting, or writing to the EPD BLE peripheral fails."""


def build_write_image_packets(
    bw: bytes | bytearray,
    red: bytes | bytearray,
    chunk_size: int,
    protocol: EpdProtocol,
) -> list[bytes]:
    """Pack BW then Red image planes into 0x30 BLE chunks for EPD-nRF5."""
    safe_chunk = max(1, int(chunk_size))
    packets: list[bytes] = []

    for plane, data in ((ImagePlane.BW, bw), (ImagePlane.RED, red)):
        offset = 0
        chunk_index = 0
        total = len(data)
        while offset < total:
            end = min(total, offset + safe_chunk)
            header = protocol.packet_header(plane=plane, is_first_chunk=(chunk_index == 0))
            packets.append(bytes([0x30, header]) + bytes(data[offset:end]))
            offset = end
            chunk_index += 1

    return packets


def parse_init_notification(text: str) -> tuple[int, EpdProtocol] | None:
    """Parse EPD-nRF5 `mtu=<N>` / `mtu=<N> rle=1` notification text."""
    trimmed = text.strip()
    match = _MTU_RE.match(trimmed)
    if not match:
        return None
    mtu = int(match.group(1))
    if mtu <= 2:
        return None
    protocol = EpdProtocol.RLE_V1A if "rle=1" in trimmed else EpdProtocol.LEGACY_V19
    return mtu, protocol


def build_set_time_packet(dt: datetime, mode: FirmwareDisplayMode) -> bytes:
    """Build EPD-nRF5 0x20 SET_TIME packet: [0x20, uint32_be(unix_ts), int8(tz_hours), uint8(mode)]."""
    aware = dt.astimezone() if dt.tzinfo is None else dt
    unix_ts = int(aware.timestamp())
    if unix_ts < 0 or unix_ts > 0xFFFFFFFF:
        raise ValueError(f"Unix timestamp out of uint32 range: {unix_ts}")
    offset = aware.utcoffset() or timedelta(0)
    tz_hours = int(round(offset.total_seconds() / 3600))
    if tz_hours < -128 or tz_hours > 127:
        raise ValueError(f"Timezone offset hours out of int8 range: {tz_hours}")
    return struct.pack(">BIbB", 0x20, unix_ts, tz_hours, int(mode.value))


def _log_ble(message: str) -> None:
    print(f"[ble] {message}", file=sys.stderr)


async def _scan_for_device(device_name: str, timeout_seconds: int) -> tuple[BLEDevice, int | None]:
    found_event = asyncio.Event()
    found_device: BLEDevice | None = None
    found_rssi: int | None = None

    def _on_detect(device: BLEDevice, adv: AdvertisementData) -> None:
        nonlocal found_device, found_rssi
        if found_event.is_set():
            return
        if device.name == device_name or adv.local_name == device_name:
            found_device = device
            if adv.rssi is not None and adv.rssi != 127:
                found_rssi = int(adv.rssi)
            found_event.set()

    scanner = BleakScanner(detection_callback=_on_detect)
    await scanner.start()
    try:
        await asyncio.wait_for(found_event.wait(), timeout=float(timeout_seconds))
    except asyncio.TimeoutError as exc:
        raise BleUploadError(f"Timed out after {timeout_seconds}s scanning for '{device_name}'") from exc
    finally:
        await scanner.stop()

    assert found_device is not None
    return found_device, found_rssi


async def upload_image_over_ble(
    device_name: str,
    image_provider: Callable[[int | None, BatteryReading | None], RenderedEpdImage],
    timeout_seconds: int = 30,
) -> None:
    """Scan for EPD-nRF5 peripheral, upload BWR image, trigger refresh, and wait 18s."""
    phase = UploadPhase.SCANNING
    _log_ble(f"Scanning for BLE device '{device_name}'...")
    device, rssi = await _scan_for_device(device_name, timeout_seconds=timeout_seconds)
    _log_ble(f"Found {device_name} (RSSI: {f'{rssi}dBm' if rssi is not None else 'n/a'}), connecting...")

    phase = UploadPhase.DISCOVERING_SERVICES
    async with BleakClient(device, timeout=float(timeout_seconds)) as client:
        control_char = client.services.get_characteristic(EPD_CONTROL_CHAR_UUID)
        if control_char is None:
            raise BleUploadError(f"EPD control characteristic {EPD_CONTROL_CHAR_UUID} not found")

        firmware_version: int | None = None
        version_char = client.services.get_characteristic(EPD_VERSION_CHAR_UUID)
        if version_char is not None:
            try:
                ver_bytes = await client.read_gatt_char(version_char)
                if ver_bytes:
                    firmware_version = int(ver_bytes[0])
                    _log_ble(f"Firmware version: 0x{firmware_version:02x}")
            except Exception as exc:
                _log_ble(f"Version read skipped: {exc}")

        ble_battery: BatteryReading | None = None
        battery_char = client.services.get_characteristic(BATTERY_LEVEL_CHAR_UUID)
        if battery_char is not None:
            try:
                bat_bytes = await client.read_gatt_char(battery_char)
                if bat_bytes:
                    pct = int(bat_bytes[0])
                    ble_battery = BatteryReading.from_percent(pct)
                    _log_ble(f"BLE battery service (2A19): {pct}%")
            except Exception as exc:
                _log_ble(f"Battery read skipped: {exc}")

        init_event = asyncio.Event()
        negotiated_mtu = 20
        protocol = EpdProtocol.RLE_V1A if (firmware_version or 0) >= 0x1A else EpdProtocol.LEGACY_V19

        def _on_notify(_sender: object, data: bytearray) -> None:
            nonlocal negotiated_mtu, protocol
            try:
                text = bytes(data).decode("utf-8")
            except UnicodeDecodeError:
                return
            parsed = parse_init_notification(text)
            if parsed is not None:
                negotiated_mtu, parsed_proto = parsed
                if parsed_proto == EpdProtocol.RLE_V1A or (firmware_version or 0) >= 0x1A:
                    protocol = EpdProtocol.RLE_V1A
                else:
                    protocol = EpdProtocol.LEGACY_V19
                init_event.set()

        await client.start_notify(control_char, _on_notify)
        try:
            phase = UploadPhase.WAITING_INIT_INFO
            await client.write_gatt_char(control_char, b"\x01", response=True)
            try:
                await asyncio.wait_for(init_event.wait(), timeout=3.0)
                _log_ble(f"Negotiated mtu={negotiated_mtu}, protocol={protocol.value}")
            except asyncio.TimeoutError:
                _log_ble(f"No mtu= notice received, falling back to mtu={negotiated_mtu}, protocol={protocol.value}")

            rendered = image_provider(rssi, ble_battery)
            max_write = getattr(control_char, "max_write_without_response_size", None) or negotiated_mtu
            chunk_size = max(18, min(negotiated_mtu - 2, int(max_write) - 2))
            packets = build_write_image_packets(
                bw=rendered.bw_bytes,
                red=rendered.red_bytes,
                chunk_size=chunk_size,
                protocol=protocol,
            )

            phase = UploadPhase.SENDING_CHUNKS
            _log_ble(f"Uploading {len(packets)} packets (chunk_size={chunk_size})...")
            for idx, pkt in enumerate(packets):
                use_response = ((idx + 1) % INTERLEAVED_ACK_INTERVAL == 0) or (idx == len(packets) - 1)
                await client.write_gatt_char(control_char, pkt, response=use_response)

            phase = UploadPhase.WAITING_REFRESH_ACK
            _log_ble("All image packets sent, sending REFRESH (0x05)...")
            await client.write_gatt_char(control_char, b"\x05", response=True)

            phase = UploadPhase.WAITING_DISPLAY_BUSY
            _log_ble(f"REFRESH ack received; waiting {int(REFRESH_SETTLE_SECONDS)}s for e-paper busy cycle...")
            await asyncio.sleep(REFRESH_SETTLE_SECONDS)
            phase = UploadPhase.DONE
            _log_ble("Display refresh complete, disconnecting cleanly.")
        except Exception as exc:
            if isinstance(exc, BleUploadError):
                raise
            raise BleUploadError(f"BLE upload failed during {phase.value}: {exc}") from exc
        finally:
            try:
                await client.stop_notify(control_char)
            except Exception:
                pass


async def set_firmware_mode_over_ble(
    device_name: str,
    mode: FirmwareDisplayMode,
    timeout_seconds: int = 30,
) -> None:
    """Scan for EPD-nRF5 peripheral, send 0x20 SET_TIME with target firmware mode, and wait 18s."""
    _log_ble(f"Scanning for BLE device '{device_name}'...")
    device, rssi = await _scan_for_device(device_name, timeout_seconds=timeout_seconds)
    _log_ble(f"Found {device_name} (RSSI: {f'{rssi}dBm' if rssi is not None else 'n/a'}), connecting...")

    async with BleakClient(device, timeout=float(timeout_seconds)) as client:
        control_char = client.services.get_characteristic(EPD_CONTROL_CHAR_UUID)
        if control_char is None:
            raise BleUploadError(f"EPD control characteristic {EPD_CONTROL_CHAR_UUID} not found")

        now = datetime.now().astimezone()
        packet = build_set_time_packet(now, mode)
        try:
            _log_ble(f"Sending SET_TIME (0x20) for firmware mode '{mode.name.lower()}' ({len(packet)} bytes)...")
            await client.write_gatt_char(control_char, packet, response=True)
            _log_ble(f"SET_TIME ack received; waiting {int(REFRESH_SETTLE_SECONDS)}s for e-paper busy cycle...")
            await asyncio.sleep(REFRESH_SETTLE_SECONDS)
            _log_ble("Firmware mode switch complete, disconnecting cleanly.")
        except Exception as exc:
            if isinstance(exc, BleUploadError):
                raise
            raise BleUploadError(f"BLE firmware mode switch failed: {exc}") from exc
