import math

from .model import Capture, SCENARIOS, Verification
from .switch import SwitchBoard


class SimBench:
    """Deterministic samples. No device access, real clock or RF timing model."""

    def __init__(self, cycle: int, profile: dict, scenario: str):
        if scenario not in SCENARIOS:
            raise ValueError("未知模拟场景")
        self.cycle = cycle
        self.config = profile
        self.s = profile["station1"]
        self.case = scenario
        self.sent = []
        self.board = SwitchBoard()
        self.seq = 0
        self.now_ms = 0

    def tag(self, slot: int) -> str:
        if self.case == "duplicate" and slot == 6:
            slot = 2
        return f"{self.cycle:010x}{slot:02x}"

    def capture(self, slot: int, attempt: int, port: str) -> Capture:
        payload = (bytes.fromhex("01 00 00 00 00 02 13 ff e0 00 0f 1a 0a")
                   + bytes.fromhex(self.tag(slot))[::-1] + bytes(7))
        expired = (self.case == "mixed" and slot == 2 and attempt == 1) or (
            self.case == "timeout" and slot == 3)
        power = -35.0 if self.case == "mixed" and slot == 3 else -13.8 + slot * .24
        wave = tuple(round(3.12 + slot * .002 + .003 * math.sin(i) -
                           (.096 if i % 12 in (3, 4) else 0), 4) for i in range(48))
        return Capture(
            self.cycle, slot, attempt, port, () if expired else (payload,) * 3,
            () if expired else (round(power, 2), round(power + .2, 2), round(power - .2, 2)),
            self.s["rf_timeout_ms"] + 1 if expired else 305 + 4 * slot,
            self.s["js_serials"][0] if attempt == 1 else "",
            wave if attempt == 1 else (),
        )

    def measure(self, slot: int) -> Capture:
        self.seq += 1
        try:
            if self.board.select(self.seq, (slot,), self.now_ms) != (slot,):
                raise ValueError("选路与槽位不符")
            sample = self.capture(slot, 1, self.s["ports"][slot - 1])
            self.now_ms += self.s["voltage_window_ms"]
            self.board.tick(self.now_ms)
            if self.board.slots != (slot,):
                raise TimeoutError("采集期间选路失效")
            return sample
        finally:
            self.board.off()

    def retest(self, slot: int, attempt: int) -> Capture:
        return self.capture(slot, attempt, self.s["retest"])

    def send_field(self, slot: int, packet: bytes) -> bytes:
        self.sent.append((slot, packet))
        if self.case == "no_ack" and slot == 3:
            raise TimeoutError("接收回执丢失")
        return bytes.fromhex("8B A1 06 00 01 2D")

    def verify(self, slot: int) -> Verification:
        code = self.tag(slot)
        if self.case in ("mixed", "wrong_code") and slot == 7:
            code = self.tag(1)
        return Verification(self.cycle, slot, code, self.tag(slot), True)

    def scan_battery(self, slots: list[int]) -> bytes:
        lines = []
        for n in reversed(slots):
            channel = self.config["station2"]["channels"][n - 1]
            volts = 2.2 if self.case == "mixed" and n == 4 else 3.0 + .01 * n
            ohms = 10.0 if self.case == "mixed" and n == 3 else 4.5 + .1 * n
            if self.case == "timeout" and n == 3:
                continue
            lines.append(f"{ohms:+.5E},{volts:+.5E},{channel:02d}\r\n")
        return "".join(lines).encode("ascii")

    def read_cells(self, slot: int) -> tuple[str, ...]:
        count = self.config["station2"].get("cells_per_slot", 2)
        codes = ["BX1-" + label + "-" + self.tag(slot) for label in "AB"[:count]]
        if self.case == "mixed" and slot == 7:
            codes[-1] = ""
        return tuple(codes)

    def read_power(self, slot: int, port: int) -> float:
        if self.case == "timeout" and slot == 3:
            raise TimeoutError
        return -33 if self.case == "mixed" and slot == 3 else -15.1 + port * .2

    def read_code(self, slot: int) -> str:
        return "" if self.case == "mixed" and slot == 7 else self.tag(slot)
