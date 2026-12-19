"""CCL1 PLC wire format. See docs/PLC.md for the handshake."""

from dataclasses import dataclass, replace
from enum import IntEnum
from struct import Struct


class Kind(IntEnum):
    HEARTBEAT = 1
    START = 2
    BUSY = 3
    RESULT = 4
    ACK = 5
    ERROR = 6
    DONE = 7


_MAGIC = b"CCL1"
_WIRE = Struct("!4sHHIBBBB")
FRAME_SIZE = _WIRE.size


@dataclass(frozen=True, slots=True)
class Frame:
    kind: Kind
    machine: int
    cycle: int
    mask: int = 0
    ng: int = 0
    hold: int = 0
    mark: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.kind, Kind):
            raise ValueError("kind must be a Kind")
        if type(self.machine) is not int or self.machine not in (1, 2, 3):
            raise ValueError("machine must be 1, 2 or 3")
        if type(self.cycle) is not int or not 1 <= self.cycle <= 0x7FFFFFFF:
            raise ValueError("cycle must be in 1..2147483647")
        for field in ("mask", "ng", "hold", "mark"):
            value = getattr(self, field)
            if type(value) is not int or not 0 <= value <= 255:
                raise ValueError(f"{field} must be an unsigned byte")
        if self.kind in (Kind.HEARTBEAT, Kind.ERROR) and self.mask:
            raise ValueError("HEARTBEAT and ERROR require zero masks")
        if self.kind not in (Kind.RESULT, Kind.ACK, Kind.DONE) and (self.ng or self.hold or self.mark):
            raise ValueError("unexpected result fields")
        if (self.ng | self.hold) & ~self.mask:
            raise ValueError("result for an empty slot")
        if self.ng & self.hold:
            raise ValueError("NG and HOLD overlap")
        if self.mark & ~self.ng:
            raise ValueError("MARK outside NG")


def encode(frame: Frame) -> bytes:
    return _WIRE.pack(
        _MAGIC, frame.kind, frame.machine, frame.cycle,
        frame.mask, frame.ng, frame.hold, frame.mark,
    )


def handshake_preview(result: Frame) -> dict:
    """Illustrate the proposed CCL1 exchange without claiming that any frame was sent."""
    if result.kind != Kind.RESULT:
        raise ValueError("预览需要同批判定")
    start = Frame(Kind.START, result.machine, result.cycle, result.mask)
    frames = [start, replace(start, kind=Kind.BUSY), result,
              replace(result, kind=Kind.ACK), replace(result, kind=Kind.DONE)]
    return {f.kind.name: encode(f).hex(" ") for f in frames}


def decode(data: bytes) -> Frame:
    if len(data) != FRAME_SIZE:
        raise ValueError(f"expected {FRAME_SIZE} bytes")
    magic, kind, machine, cycle, mask, ng, hold, mark = _WIRE.unpack(data)
    if magic != _MAGIC:
        raise ValueError("invalid CCL1 header")
    return Frame(Kind(kind), machine, cycle, mask, ng, hold, mark)


def is_reply(request: Frame, reply: Frame) -> bool:
    """Check correlation, including a correlated ERROR. Does not imply success."""
    if request.machine != reply.machine or request.cycle != reply.cycle:
        return False
    if request.kind not in (Kind.HEARTBEAT, Kind.START, Kind.ACK):
        return False
    if reply.kind == Kind.ERROR:
        return True
    if request.kind == Kind.HEARTBEAT:
        return reply == request
    if request.mask != reply.mask:
        return False
    if request.kind == Kind.START:
        return reply.kind in (Kind.BUSY, Kind.RESULT)
    return (
        reply.kind == Kind.DONE
        and request.ng == reply.ng
        and request.hold == reply.hold
        and request.mark == reply.mark
    )


class FrameReader:
    """Use one reader per TCP connection. Discard it after a framing error."""

    def __init__(self) -> None:
        self._pending = b""

    def feed(self, data: bytes) -> list[Frame]:
        buffer = self._pending + data
        complete = len(buffer) - len(buffer) % FRAME_SIZE
        self._pending = buffer[complete:]
        return [
            decode(buffer[offset:offset + FRAME_SIZE])
            for offset in range(0, complete, FRAME_SIZE)
        ]

    def finish(self) -> None:
        if self._pending:
            raise ValueError("TCP connection ended during a CCL1 frame")
