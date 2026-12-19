import unittest

from ccl.switch import SwitchBoard


class SwitchTests(unittest.TestCase):
    def test_reset_off_and_single_slots(self):
        board = SwitchBoard()
        self.assertEqual(board.slots, ())
        for slot in range(1, 9):
            self.assertEqual(board.select(slot, (slot,), 0), (slot,))
            board.off()
            board.off()
            self.assertEqual(board.slots, ())

    def test_every_two_slot_request_disconnects(self):
        board = SwitchBoard()
        seq = 0
        for a in range(1, 9):
            for b in range(1, 9):
                with self.subTest(a=a, b=b):
                    board.select(seq, (a,), seq)
                    with self.assertRaises(ValueError):
                        board.select(seq + 1, (a, b), seq)
                    self.assertEqual(board.slots, ())
                    seq += 2

    def test_break_before_address_change_even_without_explicit_off(self):
        observations = []

        class ObservedBoard(SwitchBoard):
            def off(self):
                super().off()
                observations.append(self.slots)

        board = ObservedBoard()
        board.select(0, (4,), 10)
        self.assertEqual(board.slots, (4,))
        board.select(1, (5,), 20)
        self.assertEqual(observations, [(), ()])
        self.assertEqual(board.slots, (5,))

    def test_invalid_requests_disconnect(self):
        for slots in [(), (1, 2), (5, 8), (4, 4), (2, 5, 7), (1, 9), (0,),
                      (-1,), (True,), (2.0,), ("1",), [2, 6], None]:
            with self.subTest(slots=slots):
                board = SwitchBoard()
                board.select(1, (1,), 0)
                with self.assertRaises(ValueError):
                    board.select(2, slots, 1)
                self.assertEqual(board.slots, ())
                with self.assertRaises(ValueError):
                    board.select(2, (5,), 2)
                self.assertEqual(board.slots, ())

    def test_stale_or_repeated_commands_do_not_rearm(self):
        for seq in [10, 9, -1, True, 11.0, None]:
            with self.subTest(seq=seq):
                board = SwitchBoard()
                board.select(10, (2,), 0)
                with self.assertRaises(ValueError):
                    board.select(seq, (6,), 1)
                self.assertEqual(board.slots, ())
                board.off()
                with self.assertRaises(ValueError):
                    board.select(10, (5,), 2)
                self.assertEqual(board.select(11, (7,), 3), (7,))

    def test_timeout_and_recovery_require_fresh_command(self):
        board = SwitchBoard()
        board.select(1, (5,), 50)
        deadline = 50 + board.WATCHDOG_MS
        board.tick(deadline - 1)
        self.assertEqual(board.slots, (5,))
        board.tick(deadline)
        self.assertEqual(board.slots, ())
        with self.assertRaises(ValueError):
            board.select(1, (5,), deadline)
        board.select(2, (4,), deadline)
        board.tick(deadline + board.WATCHDOG_MS + 100)
        self.assertEqual(board.slots, ())

    def test_bad_clocks_fail_closed(self):
        for now in [-1, 9, True, 11.0, None]:
            with self.subTest(now=now):
                board = SwitchBoard()
                board.select(0, (8,), 10)
                with self.assertRaises(ValueError):
                    board.tick(now)
                self.assertEqual(board.slots, ())
                with self.assertRaises(ValueError):
                    board.select(1, (1,), now)
                self.assertEqual(board.slots, ())


if __name__ == "__main__":
    unittest.main()
