"""Offline single-channel selection, independent of the physical wiring."""


class SwitchBoard:
    WATCHDOG_MS = 1000  # Simulation value, pending timing measurements.

    def __init__(self):
        self._last_seq = -1
        self._now_ms = 0
        self._deadline: int | None = None
        self._slots: tuple[int, ...] = ()

    @property
    def slots(self) -> tuple[int, ...]:
        return self._slots

    def off(self) -> None:
        self._slots = ()
        self._deadline = None

    def tick(self, now_ms: int) -> None:
        """Advance the simulated clock. Expiry never clears replay protection."""
        if type(now_ms) is not int or now_ms < self._now_ms:
            self.off()
            raise ValueError("选路时钟无效或回退")
        self._now_ms = now_ms
        if self._deadline is not None and now_ms >= self._deadline:
            self.off()

    def select(self, seq: int, slots: tuple[int, ...], now_ms: int) -> tuple[int, ...]:
        self.off()
        self.tick(now_ms)
        if type(seq) is not int or seq <= self._last_seq:
            raise ValueError("无效或过期的选路序号")
        self._last_seq = seq
        if type(slots) is not tuple or len(slots) != 1:
            raise ValueError("单台 JS320 每次只允许选通一个槽位")
        if type(slots[0]) is not int or not 1 <= slots[0] <= 8:
            raise ValueError("槽位应为 1 到 8")
        self._deadline = now_ms + self.WATCHDOG_MS
        self._slots = slots
        return self.slots
