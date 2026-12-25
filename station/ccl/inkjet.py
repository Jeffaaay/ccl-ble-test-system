"""Single-field frames and receipt acknowledgements for the 2024-05-02 protocol.

This module performs no I/O. A positive reply confirms software receipt only.
"""

from functools import reduce
from operator import xor

TCP_PORT = 5300
MAX_PACKET_BYTES = 512  # Conservative limit from section 2.1.
# Outbound commands, never receipt frames. An empty A2 field is not a blank.
BLANK_PACKET = bytes.fromhex("8B A1 06 00 04 28")
CLEAR_PACKET = bytes.fromhex("8B A1 06 00 06 2A")
_REPLY_HEADER = bytes.fromhex("8B A1 06 00")
REPLY_SIZE = 6


def field_packet(value: str) -> bytes:
    """Encode a nonblank, printable ASCII field as one A2 frame."""
    if not isinstance(value, str) or not value.isascii() or not value.isprintable():
        raise ValueError("Expected printable ASCII for one inkjet field")
    if not value.strip() or len(value) > MAX_PACKET_BYTES - 5:
        raise ValueError("Expected a nonblank field of at most 507 bytes")
    length = (len(value) + 5).to_bytes(2, "little")
    body = b"\x8b\xa2" + length + value.encode("ascii")
    return body + bytes([reduce(xor, body)])


def accepted(reply: bytes) -> bool:
    """Parse exactly one receipt. False means explicit rejection by the server."""
    if not isinstance(reply, bytes) or len(reply) != REPLY_SIZE:
        raise ValueError("Expected one complete six-byte reply")
    if not reply.startswith(_REPLY_HEADER) or reduce(xor, reply) != 0:
        raise ValueError("Invalid inkjet reply header, length or checksum")
    if reply[4] not in (1, 2):
        raise ValueError("Unexpected inkjet command in receipt stream")
    return reply[4] == 1


class ReplyStream:
    """Parse receipts from one TCP connection, failing closed on any bad frame."""

    def __init__(self) -> None:
        self._partial = b""
        self._closed = False

    def feed(self, chunk: bytes) -> list[bool]:
        """Return complete receipts in arrival order, buffering at most five bytes."""
        if self._closed:
            raise ValueError("Reply stream is closed")
        if not isinstance(chunk, bytes):
            self._closed = True
            raise ValueError("Expected a bytes chunk")
        data = self._partial + chunk
        end = len(data) - len(data) % REPLY_SIZE
        self._partial = data[end:]
        try:
            replies = [
                accepted(data[i:i + REPLY_SIZE]) for i in range(0, end, REPLY_SIZE)
            ]
            if not _REPLY_HEADER.startswith(self._partial[:4]):
                raise ValueError("Invalid inkjet reply prefix")
            if len(self._partial) == 5 and self._partial[4] not in (1, 2):
                raise ValueError("Unexpected inkjet command in receipt stream")
        except ValueError:
            # The protocol has no request ID. Resynchronizing could assign an
            # acknowledgement to the wrong label. Reconcile before reconnecting.
            self._closed = True
            raise
        return replies

    def finish(self) -> None:
        """Call on EOF to detect truncated receipts and discard this connection."""
        self._closed = True
        if self._partial:
            raise ValueError("Truncated inkjet reply at EOF")
