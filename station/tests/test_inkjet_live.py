"""No printer needed. Use temporary journals and loopback sockets only."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import socket
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import patch

from ccl import inkjet_live
from ccl.inkjet import BLANK_PACKET, CLEAR_PACKET, accepted, field_packet
from ccl.inkjet_live import Printer


HOST = "127.0.0.1"
YES = bytes.fromhex("8B A1 06 00 01 2D")
NO = bytes.fromhex("8B A1 06 00 02 2E")


def batch(key="b1", cycle=1):
    rows = []
    for i in range(1, 9):
        tag = f"11112222{i:04d}"
        failed = i in (3, 7)
        rows.append(dict(slot=i, tag_id=tag, status="FAIL" if failed else "PASS",
                         code=int(failed), print_value="" if failed else tag))
    return dict(trigger_id=key, cycle=cycle, rows=rows)


def read_exact(sock, size):
    data = bytearray()
    while len(data) < size:
        part = sock.recv(size - len(data))
        if not part:
            raise EOFError
        data.extend(part)
    return bytes(data)


def serve(listener, replies):
    """Receive one frame before each scripted receipt, then wait for client close."""
    conn, _ = listener.accept()
    with conn:
        conn.settimeout(3)
        packets = []
        for reply in replies:
            header = read_exact(conn, 4)
            packets.append(header + read_exact(conn, int.from_bytes(header[2:], "little") - 4))
            if reply is None:
                return packets
            conn.sendall(reply)
        extra = conn.recv(512)
        if extra:
            packets.append(extra)
        return packets


class PrintTest(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.printer = Printer(self.root)
        self.stop = Event()

    def run_server(self, replies, *, clear=False, failure=False):
        with socket.create_server((HOST, 0)) as server, ThreadPoolExecutor(1) as pool:
            server.settimeout(3)
            result = pool.submit(serve, server, replies)
            args = (HOST, server.getsockname()[1], self.stop)
            def run():
                if clear:
                    self.printer.clear(*args)
                else:
                    self.printer.send_batch(batch(), *args)
            if failure:
                with self.assertRaises((ValueError, OSError)):
                    run()
            else:
                run()
            return result.result(timeout=4)

    def test_frames_including_failure_placeholders(self):
        for i in range(1, 5):
            packet = bytes.fromhex("8B A2 11 00 31 31 31 31 32 32 32 32 30 30 30") + bytes([48+i, 56+i])
            self.assertEqual(field_packet(f"11112222{i:04d}"), packet)
        self.assertEqual(BLANK_PACKET, bytes.fromhex("8B A1 06 00 04 28"))
        self.assertEqual(CLEAR_PACKET, bytes.fromhex("8B A1 06 00 06 2A"))
        for command in (BLANK_PACKET, CLEAR_PACKET):
            with self.assertRaises(ValueError):
                accepted(command)
        packets = self.run_server([YES] * 8)
        self.assertEqual(packets, [field_packet(r["tag_id"]) if r["code"] == 0 else BLANK_PACKET
                                   for r in batch()["rows"]])
        with closing(sqlite3.connect(self.printer.path)) as db:
            self.assertEqual(db.execute("SELECT packet,reply FROM frames ORDER BY position").fetchall(),
                             [(p, YES) for p in packets])
        again = Printer(self.root)
        last = again.state()["last"]
        self.assertEqual((last["state"], last["accepted"], last["total"]), ("RECEIVED", 8, 8))
        with patch.object(socket, "create_connection") as connect:
            for job in (batch(), batch("b1", 2), batch("b2", 1)):
                with self.assertRaises(ValueError):
                    again.send_batch(job, HOST, 5300, self.stop)
            connect.assert_not_called()
        self.assertEqual(again.state(), dict(last=last, blocked=False))

    def test_only_explicit_clear(self):
        self.assertEqual(self.run_server([YES], clear=True), [CLEAR_PACKET])
        last = self.printer.state()["last"]
        self.assertEqual((last["cycle"], last["state"], last["total"]), (None, "RECEIVED", 1))
        self.assertEqual(self.run_server([NO], clear=True, failure=True), [CLEAR_PACKET])
        state = self.printer.state()
        self.assertTrue(state["blocked"])
        self.assertNotEqual(last["key"], state["last"]["key"])
        with self.assertRaises(ValueError):
            self.printer.resolve(last["key"])

    def test_bad_plan_never_opens_connection(self):
        with patch.object(socket, "create_connection") as connect:
            jobs = [batch("", 1), batch("@clear.123", 1), batch("bad", True), batch("x", 0)]
            for change in [dict(status="HOLD", code=None), dict(slot=True), dict(code=True),
                           dict(print_value=None), dict(print_value="000000000000"),
                           dict(print_value="not-an-id"), dict(print_value="111122220004"),
                           dict(print_value="111122220001", tag_id="111122220001")]:
                job = batch()
                job["rows"][-1].update(change)
                jobs.append(job)
            job = batch()
            job["rows"][2]["print_value"] = "111122220003"
            jobs.append(job)
            jobs.append(dict(batch(), rows=batch()["rows"][:7]))
            for job in jobs:
                with self.assertRaises(ValueError):
                    self.printer.send_batch(job, HOST, 5300, self.stop)
            for host, port in (("", 5300), ("0.0.0.0", 5300), ("localhost", 5300), (HOST, True), (HOST, 65536)):
                with self.assertRaises(ValueError):
                    self.printer.send_batch(batch(), host, port, self.stop)
            self.assertEqual(self.printer.state(), dict(last=None, blocked=False))
            connect.assert_not_called()

    def test_reject_partial_invalid_duplicate_eof_and_timeout_halt_job(self):
        for i, reply in enumerate((NO, YES[:-1] + b"x", YES + YES, YES + b"x", None, YES[:3], b"", b"x")):
            with self.subTest(reply=reply), patch.object(inkjet_live, "_TIMEOUT", .25):
                self.printer = Printer(self.root / str(i))
                self.assertEqual(len(self.run_server([YES, reply], failure=True)), 2)
                state = self.printer.state()
                self.assertTrue(state["blocked"])
                self.assertEqual(state["last"]["accepted"], 1)
                self.assertTrue(state["last"]["message"])
                with closing(sqlite3.connect(self.printer.path)) as db:
                    raw = db.execute("SELECT reply FROM frames ORDER BY position").fetchall()
                    self.assertEqual(raw, [(YES,), (reply or b"",)] + [(None,)] * 6)

    def test_split_receipt_and_delayed_duplicate(self):
        with patch.object(socket, "create_connection") as connect, patch.object(inkjet_live.select, "select") as wait:
            sock = connect.return_value.__enter__.return_value
            wait.return_value = ([], [], [])
            sock.recv.side_effect = [bytes([v]) for v in YES] * 8
            self.printer.send_batch(batch(), HOST, 5300, self.stop)
            self.assertEqual(sock.sendall.call_count, 8)
            sock.reset_mock()
            sock.recv.side_effect = [YES, YES]
            wait.side_effect = [([], [], []), ([sock], [], [])]
            with self.assertRaisesRegex(ValueError, "额外"):
                self.printer.send_batch(batch("b2", 2), HOST, 5300, self.stop)
            self.assertEqual(sock.sendall.call_count, 1)
            self.assertTrue(self.printer.state()["blocked"])

    def test_unsolicited_receipt_before_first_frame_and_disconnect_after_ack(self):
        with patch.object(socket, "create_connection") as connect, patch.object(inkjet_live.select, "select") as wait:
            sock = connect.return_value.__enter__.return_value
            wait.side_effect = [([sock], [], []), ([], [], []), ([sock], [], [])]
            sock.recv.side_effect = [YES, YES, b""]
            with self.assertRaisesRegex(ValueError, "额外"):
                self.printer.send_batch(batch(), HOST, 5300, self.stop)
            sock.sendall.assert_not_called()
            self.printer.resolve("b1")
            with self.assertRaisesRegex(ValueError, "断开"):
                self.printer.send_batch(batch("b2", 2), HOST, 5300, self.stop)
            sock.sendall.assert_called_once()
            self.assertTrue(self.printer.state()["blocked"])

    def test_stop_during_partial_receipt_never_sends_next_frame(self):
        with patch.object(socket, "create_connection") as connect, patch.object(inkjet_live.select, "select") as wait:
            sock = connect.return_value.__enter__.return_value
            wait.return_value = ([], [], [])
            def fragment(size):
                self.stop.set()
                return YES[:3]
            sock.recv.side_effect = fragment
            with self.assertRaisesRegex(ValueError, "中断"):
                self.printer.send_batch(batch(), HOST, 5300, self.stop)
            sock.sendall.assert_called_once()
            self.assertTrue(self.printer.state()["blocked"])
            self.assertEqual(self.printer.state()["last"]["accepted"], 0)

    def test_interruption_blocks_after_restart_and_reconciliation_never_retries(self):
        with patch.object(socket, "create_connection") as connect, patch.object(inkjet_live.select, "select") as wait:
            wait.return_value = ([], [], [])
            sock = connect.return_value.__enter__.return_value
            sock.recv.side_effect = [YES, KeyboardInterrupt]
            with self.assertRaises(KeyboardInterrupt):
                self.printer.send_batch(batch(), HOST, 5300, self.stop)
            self.assertEqual(sock.sendall.call_count, 2)
            again = Printer(self.root)
            state = again.state()
            self.assertTrue(state["blocked"])
            self.assertEqual(state["last"]["state"], "HOLD")
            self.assertEqual(state["last"]["accepted"], 1)
            with self.assertRaises(ValueError):
                again.clear(HOST, 5300, self.stop)
            with self.assertRaises(ValueError):
                again.send_batch(batch("b2", 2), HOST, 5300, self.stop)
            with self.assertRaises(ValueError):
                again.resolve("another")
            again.resolve("b1")
            self.assertFalse(again.state()["blocked"])
            self.assertEqual(again.state()["last"]["state"], "RESOLVED")
            with self.assertRaises(ValueError):
                again.send_batch(batch(), HOST, 5300, self.stop)
            connect.assert_called_once()
            sock.recv.side_effect = [YES] * 8
            again.send_batch(batch("b2", 2), HOST, 5300, self.stop)
            self.assertEqual(connect.call_count, 2)

    def test_no_retry_after_connect_failure_and_preemptive_stop(self):
        with patch.object(socket, "create_connection", side_effect=ConnectionRefusedError) as connect:
            with self.assertRaises(ValueError):
                self.printer.send_batch(batch(), HOST, 5300, self.stop)
            self.assertTrue(self.printer.state()["blocked"])
            self.printer.resolve("b1")
            self.stop.set()
            with self.assertRaises(ValueError):
                self.printer.send_batch(batch("b2", 2), HOST, 5300, self.stop)
            self.assertTrue(self.printer.state()["blocked"])
            connect.assert_called_once()

    def test_concurrent_requests_reserve_one_job_before_network_io(self):
        connected, resume = Event(), Event()
        def pause(*args, **kwargs):
            connected.set()
            resume.wait(3)
            raise ConnectionRefusedError
        with patch.object(socket, "create_connection", side_effect=pause) as connect, ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.printer.send_batch, batch(), HOST, 5300, self.stop)
            try:
                self.assertTrue(connected.wait(2))
                self.assertTrue(self.printer.state()["blocked"])
                with self.assertRaises(ValueError):
                    self.printer.resolve("b1")
                with self.assertRaises(ValueError):
                    self.printer.send_batch(batch("b2", 2), HOST, 5300, self.stop)
            finally:
                resume.set()
            with self.assertRaises(ValueError):
                future.result(timeout=3)
            connect.assert_called_once()
