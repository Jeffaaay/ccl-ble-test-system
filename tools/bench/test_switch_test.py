"""Offline tests. Never dial the configured hardware address."""

from contextlib import redirect_stderr, redirect_stdout
import io
import socket
import unittest
from unittest.mock import Mock, call, patch

if __package__:
    from . import switch_test as tool
else:
    import switch_test as tool


HELLO = b"HELLO 2EN 0.1.1\n"
IDLE = b"STATUS IDLE 0 0 0\n"
OFF = b"OFF\n"
QUERY = [b"HELLO\n", b"STATUS\n"]


class BenchTests(unittest.TestCase):
    def setUp(self):
        self.sock = Mock(spec=socket.socket)
        self.sock.__enter__ = Mock(return_value=self.sock)
        self.sock.__exit__ = Mock(return_value=False)
        self.connect = self.patched(tool.socket, "create_connection", return_value=self.sock)
        self.select = self.patched(tool.select, "select", return_value=([], [], []))
        self.sleep = self.patched(tool.time, "sleep")

    def patched(self, obj, name, **opts):
        p = patch.object(obj, name, **opts)
        self.addCleanup(p.stop)
        return p.start()

    def check_session(self, args, chunks, expected, exit_code=0):
        self.sock.reset_mock()
        self.sock.recv.side_effect = chunks
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            code = tool.main(args)
        self.assertEqual(code, exit_code, err.getvalue())
        self.assertEqual(self.sock.sendall.call_args_list, [call(line) for line in expected])
        self.sock.__exit__.assert_called_once()
        return out.getvalue(), err.getvalue()

    def test_default_only_queries_and_handles_split_lines(self):
        out, _ = self.check_session([], [b"HEL", HELLO[3:], IDLE[:10], IDLE[10:]], QUERY)
        self.assertIn("STATUS IDLE 0 0 0", out)
        self.connect.assert_called_once_with(("192.168.8.180", 5500), timeout=2.0)
        self.sleep.assert_not_called()

    def test_explicit_off_only(self):
        self.check_session(["--off"], [HELLO, OFF], [b"HELLO\n", OFF])

    def test_fault_query_never_resets(self):
        out, _ = self.check_session([], [HELLO, b"STATUS FAULT 1 0 0\n"], QUERY)
        self.assertIn("STATUS FAULT", out)

    def test_explicit_fault_reset_only(self):
        reset = b"RESET_FAULT\n"
        self.check_session(["--reset-fault"], [HELLO, reset], [b"HELLO\n", reset])
        for reply in (OFF, b"ERR FAULT\n", TimeoutError()):
            with self.subTest(reply=reply):
                self.check_session(["--reset-fault"], [HELLO, reply],
                                   [b"HELLO\n", reset, OFF], 1)
        self.sleep.assert_not_called()

    def test_invalid_choices_never_connect(self):
        for args in ("--select 0 0", "--select 1 4", "--select 5 8", "--select -1 5",
                     "--select 3 9", "--select 3", "--four", "--four-rounds --off",
                     "--reset-fault --select 1 5", "--reset-fault --four-rounds",
                     "--reset-fault --off",
                     "--host hostname", "--port 0", "--port 65536"):
            with self.subTest(args=args), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                tool.main(args.split())
        self.connect.assert_not_called()

    def test_single_a_single_b_and_pair(self):
        for a, b in ((4, 0), (0, 5), (1, 8)):
            with self.subTest(a=a, b=b):
                target = f"1 {a} {b}\n".encode()
                self.check_session(["--select", str(a), str(b)],
                                   [HELLO, IDLE, b"READY " + target, OFF],
                                   QUERY + [b"SELECT " + target, OFF])
        self.assertEqual(self.sleep.call_args_list, [call(0.25)] * 3)

    def test_four_rounds_increment_and_turn_off_between_pairs(self):
        replies = [HELLO, IDLE]
        sent = QUERY.copy()
        for target in (b"1 1 5\n", b"2 2 6\n", b"3 3 7\n", b"4 4 8\n"):
            replies.extend([b"READY " + target, OFF])
            sent.extend([b"SELECT " + target, OFF])
        self.check_session(["--four-rounds"], replies, sent)
        self.assertEqual(self.sleep.call_args_list, [call(0.25)] * 4)

    def test_legacy_wiring_never_receives_select(self):
        self.check_session(["--four-rounds"], [b"HELLO A01 0.1.0\n"], [b"HELLO\n", OFF], 1)
        self.sleep.assert_not_called()

    def test_do_not_arm_wrong_board_or_active_session(self):
        self.check_session(["--four-rounds"], [b"HELLO A02 0.1.0\n"], [b"HELLO\n", OFF], 1)
        for status in (b"FAULT 1 0 0", b"BUSY 1 1 5", b"READY 2 0 6",
                       b"IDLE 7 0 0", b"IDLE 0 1 0", b"OTHER 0 0 0"):
            with self.subTest(status=status):
                self.check_session(["--four-rounds"], [HELLO, b"STATUS " + status + b"\n"],
                                   QUERY + [OFF], 1)

    def test_wrong_seq_or_slots_error_malformed_and_disconnect_close_without_retry(self):
        for reply in (b"READY 2 1 5\n", b"READY 1 2 5\n", b"READY 1 1 6\n",
                      b"READY 1 1 5\nOFF\n", b"READY 1 1 5\r\n", b"ERR INVALID\n",
                      b"\xff\n", b"X" * 129, b"", ConnectionResetError()):
            with self.subTest(reply=reply):
                self.check_session(["--four-rounds"], [HELLO, IDLE, reply],
                                   QUERY + [b"SELECT 1 1 5\n", OFF], 1)
        self.sleep.assert_not_called()

    def test_late_ready_after_timeout_is_never_consumed(self):
        self.check_session(["--four-rounds"], [HELLO, IDLE, TimeoutError(), b"READY 1 1 5\n"],
                           QUERY + [b"SELECT 1 1 5\n", OFF], 1)
        self.assertEqual(self.sock.recv.call_count, 3)
        self.sleep.assert_not_called()

    def test_fragmented_response_cannot_extend_request_deadline(self):
        self.patched(tool.time, "monotonic", side_effect=[0, 0.1, 0.4, 0.55])
        self.check_session(["--four-rounds"], [HELLO[:5], HELLO[5:]],
                           [b"HELLO\n", OFF], 1)

    def test_stale_buffer_before_select_stops_the_session(self):
        self.select.side_effect = [([], [], []), ([], [], []), ([self.sock], [], [])]
        self.check_session(["--four-rounds"], [HELLO, IDLE], QUERY + [OFF], 1)

    def test_lost_or_invalid_off_never_advances_or_repeats(self):
        for reply in (TimeoutError(), b"READY 1 1 5\n", b"ERR STOP\n"):
            with self.subTest(reply=reply):
                self.check_session(["--four-rounds"], [HELLO, IDLE, b"READY 1 1 5\n", reply],
                                   QUERY + [b"SELECT 1 1 5\n", OFF], 1)

    def test_interrupt_while_selected_attempts_off_then_disconnects(self):
        self.sleep.side_effect = KeyboardInterrupt()
        self.check_session(["--four-rounds"], [HELLO, IDLE, b"READY 1 1 5\n"],
                           QUERY + [b"SELECT 1 1 5\n", OFF], 130)


if __name__ == "__main__":
    unittest.main()
