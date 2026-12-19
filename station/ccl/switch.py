"""Offline two-bank selector for the A01 STM32 board, without GPIO or transport."""


class SwitchBoard:
    WATCHDOG_MS = 1000  # Simulation value, pending timing measurements.

    def __init__(self):
        self._last_seq = -1
        self._now_ms = 0
        self._deadline: int | None = None
        self._addresses = (0, 0)
        # Each bank has one logical enable shared by its positive and negative paths.
        self._enabled = (False, False)

    @property
    def slots(self) -> tuple[int, ...]:
        """Read the commanded slots in A, B order."""
        return tuple(
            bank * 4 + self._addresses[bank] + 1
            for bank in range(2) if self._enabled[bank]
        )

    def off(self) -> None:
        self._enabled = (False, False)
        self._deadline = None

    def tick(self, now_ms: int) -> None:
        """Advance the simulated clock. Expiry never clears replay protection."""
        if type(now_ms) is not int or now_ms < self._now_ms:
            self.off()
            raise ValueError("选路时钟无效或回退")
        self._now_ms = now_ms
        if self._deadline is not None and now_ms >= self._deadline:
            self.off()

    def _set_addresses(self, a: int, b: int) -> None:
        if any(self._enabled):
            raise RuntimeError("改地址前必须关闭两组使能")
        self._addresses = (a, b)

    def select(self, seq: int, slots: tuple[int, ...], now_ms: int) -> tuple[int, ...]:
        """Break both paths first. Invalid or replayed requests leave both banks off."""
        self.off()
        self.tick(now_ms)
        if type(seq) is not int or seq <= self._last_seq:
            raise ValueError("无效或过期的选路序号")
        self._last_seq = seq
        if type(slots) is not tuple or len(slots) not in (1, 2):
            raise ValueError("请选择一个或两个槽位")
        addresses = [0, 0]
        enabled = [False, False]
        for slot in slots:
            if type(slot) is not int or not 1 <= slot <= 8:
                raise ValueError("槽位应为 1 到 8")
            bank, address = divmod(slot - 1, 4)
            if enabled[bank]:
                raise ValueError("同组无法同时选通两个槽位")
            addresses[bank] = address
            enabled[bank] = True
        self._set_addresses(*addresses)
        self._deadline = now_ms + self.WATCHDOG_MS
        self._enabled = tuple(enabled)
        return self.slots
