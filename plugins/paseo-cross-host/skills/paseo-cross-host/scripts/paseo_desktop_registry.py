#!/usr/bin/env python3
"""Read Paseo Desktop's Chromium localStorage host registry without dependencies."""

from __future__ import annotations

import base64
import json
import os
import struct
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlencode


REGISTRY_KEY = b"@paseo:daemon-registry"
TABLE_MAGIC = bytes.fromhex("57fb808b247547db")
BLOCK_TRAILER_SIZE = 5
TABLE_FOOTER_SIZE = 48


class DesktopRegistryError(RuntimeError):
    """Paseo Desktop registry could not be read or converted safely."""


@dataclass(frozen=True)
class _Record:
    key: bytes
    value: bytes
    sequence: int
    record_type: int


def _varint(data: bytes, offset: int) -> tuple[int, int]:
    value = 0
    for shift in range(0, 70, 7):
        if offset >= len(data):
            raise ValueError("truncated varint")
        byte = data[offset]
        offset += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, offset
    raise ValueError("invalid varint")


def _snappy(data: bytes) -> bytes:
    expected, cursor = _varint(data, 0)
    output = bytearray()
    while cursor < len(data):
        tag = data[cursor]
        cursor += 1
        kind = tag & 0x03
        if kind == 0:
            length = tag >> 2
            if length < 60:
                length += 1
            else:
                count = length - 59
                if count > 4 or cursor + count > len(data):
                    raise ValueError("invalid snappy literal")
                length = int.from_bytes(data[cursor : cursor + count], "little") + 1
                cursor += count
            end = cursor + length
            if end > len(data):
                raise ValueError("truncated snappy literal")
            output.extend(data[cursor:end])
            cursor = end
            continue
        if kind == 1:
            length = 4 + ((tag >> 2) & 0x07)
            if cursor >= len(data):
                raise ValueError("truncated snappy copy")
            distance = ((tag & 0xE0) << 3) | data[cursor]
            cursor += 1
        elif kind == 2:
            length = 1 + (tag >> 2)
            if cursor + 2 > len(data):
                raise ValueError("truncated snappy copy")
            distance = int.from_bytes(data[cursor : cursor + 2], "little")
            cursor += 2
        else:
            length = 1 + (tag >> 2)
            if cursor + 4 > len(data):
                raise ValueError("truncated snappy copy")
            distance = int.from_bytes(data[cursor : cursor + 4], "little")
            cursor += 4
        if distance <= 0 or distance > len(output):
            raise ValueError("invalid snappy copy distance")
        for _ in range(length):
            output.append(output[-distance])
    if len(output) != expected:
        raise ValueError("snappy length mismatch")
    return bytes(output)


def _block_entries(data: bytes) -> Iterator[tuple[bytes, bytes]]:
    if len(data) < 4:
        return
    restart_count = struct.unpack_from("<I", data, len(data) - 4)[0]
    entries_end = len(data) - (restart_count + 1) * 4
    if restart_count < 1 or entries_end < 0:
        raise ValueError("invalid LevelDB restart table")
    cursor = 0
    previous = b""
    while cursor < entries_end:
        shared, cursor = _varint(data, cursor)
        unshared, cursor = _varint(data, cursor)
        value_length, cursor = _varint(data, cursor)
        if shared > len(previous):
            raise ValueError("invalid shared LevelDB key")
        key_end = cursor + unshared
        value_end = key_end + value_length
        if value_end > entries_end:
            raise ValueError("truncated LevelDB entry")
        key = previous[:shared] + data[cursor:key_end]
        yield key, data[key_end:value_end]
        previous = key
        cursor = value_end


def _block(stream, offset: int, length: int) -> bytes:
    stream.seek(offset)
    data = stream.read(length)
    trailer = stream.read(BLOCK_TRAILER_SIZE)
    if len(data) != length or len(trailer) != BLOCK_TRAILER_SIZE:
        raise ValueError("truncated LevelDB block")
    compression = trailer[0]
    if compression == 0:
        return data
    if compression == 1:
        return _snappy(data)
    raise ValueError(f"unsupported LevelDB compression type {compression}")


def _handle(data: bytes, offset: int = 0) -> tuple[int, int, int]:
    block_offset, cursor = _varint(data, offset)
    length, cursor = _varint(data, cursor)
    return block_offset, length, cursor


def _table_records(path: Path) -> Iterator[_Record]:
    with path.open("rb") as stream:
        stream.seek(0, os.SEEK_END)
        size = stream.tell()
        if size < TABLE_FOOTER_SIZE:
            return
        stream.seek(size - len(TABLE_MAGIC))
        if stream.read(len(TABLE_MAGIC)) != TABLE_MAGIC:
            return
        stream.seek(size - TABLE_FOOTER_SIZE)
        footer = stream.read(TABLE_FOOTER_SIZE)
        _, _, cursor = _handle(footer)
        index_offset, index_length, _ = _handle(footer, cursor)
        index = _block(stream, index_offset, index_length)
        for _, raw_handle in _block_entries(index):
            data_offset, data_length, _ = _handle(raw_handle)
            data = _block(stream, data_offset, data_length)
            for internal_key, value in _block_entries(data):
                if len(internal_key) < 8:
                    continue
                packed = int.from_bytes(internal_key[-8:], "little")
                yield _Record(
                    key=internal_key[:-8],
                    value=value,
                    sequence=packed >> 8,
                    record_type=packed & 0xFF,
                )


def _batch_records(data: bytes) -> Iterator[_Record]:
    if len(data) < 12:
        return
    sequence = struct.unpack_from("<Q", data, 0)[0]
    count = struct.unpack_from("<I", data, 8)[0]
    cursor = 12
    for index in range(count):
        if cursor >= len(data):
            return
        record_type = data[cursor]
        cursor += 1
        key_length, cursor = _varint(data, cursor)
        key_end = cursor + key_length
        if key_end > len(data):
            return
        key = data[cursor:key_end]
        cursor = key_end
        value = b""
        if record_type == 1:
            value_length, cursor = _varint(data, cursor)
            value_end = cursor + value_length
            if value_end > len(data):
                return
            value = data[cursor:value_end]
            cursor = value_end
        elif record_type != 0:
            return
        yield _Record(key, value, sequence + index, record_type)


def _log_records(path: Path) -> Iterator[_Record]:
    fragments = bytearray()
    with path.open("rb") as stream:
        while block := stream.read(32768):
            cursor = 0
            while cursor + 7 <= len(block):
                _, length, fragment_type = struct.unpack_from("<IHB", block, cursor)
                cursor += 7
                if length == 0 or fragment_type == 0:
                    break
                end = cursor + length
                if end > len(block):
                    break
                payload = block[cursor:end]
                cursor = end
                if fragment_type == 1:
                    yield from _batch_records(payload)
                    fragments.clear()
                elif fragment_type == 2:
                    fragments = bytearray(payload)
                elif fragment_type == 3 and fragments:
                    fragments.extend(payload)
                elif fragment_type == 4 and fragments:
                    fragments.extend(payload)
                    yield from _batch_records(bytes(fragments))
                    fragments.clear()


def _latest_registry_value(directory: Path) -> bytes | None:
    latest: _Record | None = None
    for path in sorted((*directory.glob("*.ldb"), *directory.glob("*.log"))):
        reader = _table_records if path.suffix == ".ldb" else _log_records
        try:
            for record in reader(path):
                if REGISTRY_KEY not in record.key:
                    continue
                if latest is None or record.sequence >= latest.sequence:
                    latest = record
        except (OSError, ValueError):
            continue
    if latest is None or latest.record_type == 0:
        return None
    return latest.value


def _registry_candidates() -> list[Path]:
    override = os.environ.get("PASEO_DESKTOP_REGISTRY")
    if override:
        return [Path(override).expanduser()]
    if sys.platform == "darwin":
        roots = [Path.home() / "Library" / "Application Support" / "Paseo"]
    elif os.name == "nt":
        appdata = os.environ.get("APPDATA")
        roots = [Path(appdata) / "Paseo"] if appdata else []
    else:
        config = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
        roots = [config / "Paseo", config / "paseo"]
    return [root / "Local Storage" / "leveldb" for root in roots]


def _decode_registry(value: bytes) -> list[dict[str, Any]]:
    if not value:
        return []
    if value[0] == 0:
        text = value[1:].decode("utf-16-le")
    elif value[0] == 1:
        text = value[1:].decode("latin-1")
    else:
        text = value.decode("utf-8")
    payload = json.loads(text)
    if not isinstance(payload, list):
        raise DesktopRegistryError("Paseo Desktop host registry is not a list")
    return [
        profile
        for profile in payload
        if isinstance(profile, dict)
        and isinstance(profile.get("serverId"), str)
        and profile["serverId"]
        and isinstance(profile.get("connections"), list)
    ]


def load_profiles() -> tuple[list[dict[str, Any]], Path | None]:
    """Return current Paseo Desktop host profiles and their LevelDB directory."""
    for directory in _registry_candidates():
        if not directory.is_dir():
            continue
        value = _latest_registry_value(directory)
        if value is None:
            continue
        try:
            return _decode_registry(value), directory
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise DesktopRegistryError(
                f"cannot decode Paseo Desktop host registry at {directory}"
            ) from exc
    return [], None


def target_from_profile(profile: dict[str, Any]) -> str:
    """Convert one stored profile into a PASEO_HOST value."""
    connections = [
        item for item in profile.get("connections", []) if isinstance(item, dict)
    ]
    preferred = profile.get("preferredConnectionId")
    ordered = sorted(
        enumerate(connections),
        key=lambda item: (item[1].get("id") != preferred, item[0]),
    )
    for _, connection in ordered:
        kind = connection.get("type")
        if kind == "directTcp":
            endpoint = connection.get("endpoint")
            if not isinstance(endpoint, str) or not endpoint:
                continue
            query: dict[str, str] = {}
            if connection.get("useTls") is True:
                query["ssl"] = "true"
            password = connection.get("password")
            if isinstance(password, str) and password:
                query["password"] = password
            return f"tcp://{endpoint}" + (f"?{urlencode(query)}" if query else "")
        if kind == "relay":
            server_id = profile.get("serverId")
            endpoint = connection.get("relayEndpoint")
            public_key = connection.get("daemonPublicKeyB64")
            if not all(
                isinstance(value, str) and value
                for value in (server_id, endpoint, public_key)
            ):
                continue
            relay: dict[str, Any] = {"endpoint": endpoint}
            if isinstance(connection.get("useTls"), bool):
                relay["useTls"] = connection["useTls"]
            offer = {
                "v": 2,
                "serverId": server_id,
                "daemonPublicKeyB64": public_key,
                "relay": relay,
            }
            encoded = base64.urlsafe_b64encode(
                json.dumps(offer, separators=(",", ":")).encode()
            ).rstrip(b"=")
            return f"https://paseo.sh/#offer={encoded.decode()}"
    raise DesktopRegistryError("Paseo Desktop host has no supported connection")
