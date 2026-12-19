"""Offline decoding for the CCL manufacturing payload in the v0.5.0 reference format."""

import csv
import re

_SIZE = 26
# AD length, manufacturer type, company ID (LE), format length, product, version.
_FORMAT = bytes.fromhex("13 FF E0 00 0F 1A 0A")
_ID = re.compile(r"[0-9a-fA-F]{12}")
_BINARY_BYTE = re.compile(r"[01]{8}")


def parse_cmp180_response(text: str) -> bytes:
    """Decode one successful CMP180 DPAYload CSV reply into corrected bytes."""
    if not isinstance(text, str):
        raise ValueError("Expected one text DPAYload reply")
    line = text.removesuffix("\n").removesuffix("\r")
    if not line or "\n" in line or "\r" in line:
        raise ValueError("Expected exactly one DPAYload record")
    try:
        fields = next(csv.reader([line], strict=True, skipinitialspace=True))
    except csv.Error as exc:
        raise ValueError("Malformed DPAYload CSV") from exc
    if len(fields) != 2 + _SIZE or fields[:2] != ["0", str(_SIZE)]:
        raise ValueError("Expected CMP180 status 0 and exactly 26 bytes")
    bits = fields[2:]
    if any(not _BINARY_BYTE.fullmatch(b) for b in bits):
        raise ValueError("Expected eight binary digits per DPAYload byte")
    # The CMP180 returns each byte least-significant bit first.
    return bytes(int(b[::-1], 2) for b in bits)


def _check_format(corrected: bytes) -> None:
    if not isinstance(corrected, bytes) or len(corrected) != _SIZE:
        raise ValueError("Expected 26 corrected bytes")
    if corrected[6:13] != _FORMAT:
        raise ValueError("Unexpected CCL manufacturing payload format")


def _validated_id(value: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value) or value == "000000000000":
        raise ValueError("Expected a non-placeholder 12-digit hexadecimal Tag ID")
    return value.lower()


def decode_tag_id(corrected: bytes) -> str:
    """Read the six-byte little-endian Tag ID, preserving leading zeros."""
    _check_format(corrected)
    return _validated_id(corrected[13:19][::-1].hex())


def decode_mac_address(corrected: bytes) -> str:
    """Return the advertiser address for diagnostics, separately from the ID."""
    _check_format(corrected)
    return corrected[:6][::-1].hex(":")


def consensus(ids: list[str]) -> str:
    """Require matching identities for channels 37, 38, 39 of ONE slot and run."""
    if not isinstance(ids, list) or len(ids) != 3:
        raise ValueError("Expected one Tag ID per channel (37, 38, 39)")
    first, second, third = (_validated_id(value) for value in ids)
    if not first == second == third:
        raise ValueError("Channel Tag IDs disagree")
    return first
