import socket
import unittest
from dataclasses import replace

from ccl.plc import FRAME_SIZE, Frame, FrameReader, Kind, decode, encode, is_reply


START = Frame(Kind.START, 2, 42, 0xEF)
RESULT = Frame(Kind.RESULT, 2, 42, 0xEF, 0x04, 0x80, 0x04)
ACK = replace(RESULT, kind=Kind.ACK)
DONE = replace(RESULT, kind=Kind.DONE)
START_BYTES = bytes.fromhex("43 43 4C 31 00 02 00 02 00 00 00 2A EF 00 00 00")
RESULT_BYTES = bytes.fromhex("43 43 4C 31 00 04 00 02 00 00 00 2A EF 04 80 04")


class WireTest(unittest.TestCase):
    def test_fixed_vectors(self):
        self.assertEqual(FRAME_SIZE, 16)
        for frame, expected in (
            (START, START_BYTES),
            (RESULT, RESULT_BYTES),
            (Frame(Kind.HEARTBEAT, 1, 1), b"CCL1" + bytes.fromhex("0001 0001 00000001 00000000")),
            (Frame(Kind.BUSY, 3, 2147483647, 255), b"CCL1" + bytes.fromhex("0003 0003 7FFFFFFF FF000000")),
            (ACK, b"CCL1" + bytes.fromhex("0005 0002 0000002A EF048004")),
            (Frame(Kind.ERROR, 2, 42), b"CCL1" + bytes.fromhex("0006 0002 0000002A 00000000")),
            (DONE, b"CCL1" + bytes.fromhex("0007 0002 0000002A EF048004")),
        ):
            with self.subTest(frame=frame):
                self.assertEqual(encode(frame), expected)
                self.assertEqual(decode(expected), frame)

    def test_empty_slot_map_and_unmarked_ng(self):
        for kind in Kind:
            frame = Frame(kind, 1, 99)
            self.assertEqual(decode(encode(frame)), frame)
        some_marked = Frame(Kind.RESULT, 3, 77, 255, 0x81, 0x02, 0x80)
        self.assertEqual(decode(encode(some_marked)), some_marked)

    def test_invalid_frame_fields(self):
        for field, values in {
            "kind": [None, 2, "START"],
            "machine": [0, 4, True, 1.0],
            "cycle": [0, -1, 2147483648, False, 2.0],
            **{name: [-1, 256, True, 3.5] for name in ("mask", "ng", "hold", "mark")},
        }.items():
            for value in values:
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    replace(RESULT, **{field: value})

    def test_malformed_wire_input(self):
        for raw in (
            START_BYTES[:-1],
            START_BYTES + b"\x00",
            b"CCL2" + START_BYTES[4:],
            b"CCL1" + bytes.fromhex("0008 0002 0000002A EF000000"),
            b"CCL1" + bytes.fromhex("0002 0200 0000002A EF000000"),
            b"CCL1" + bytes.fromhex("0002 0002 00000000 EF000000"),
            b"CCL1" + bytes.fromhex("0002 0002 80000000 EF000000"),
            b"CCL1" + bytes.fromhex("0001 0002 0000002A 01000000"),
            b"CCL1" + bytes.fromhex("0006 0002 0000002A EF000000"),
            b"CCL1" + bytes.fromhex("0002 0002 0000002A EF040000"),
            b"CCL1" + bytes.fromhex("0003 0002 0000002A EF000400"),
            RESULT_BYTES[:12] + bytes.fromhex("EF100000"),
            RESULT_BYTES[:12] + bytes.fromhex("EF001000"),
            RESULT_BYTES[:12] + bytes.fromhex("EF040400"),
            RESULT_BYTES[:12] + bytes.fromhex("EF040002"),
        ):
            with self.subTest(raw=raw.hex()), self.assertRaises(ValueError):
                decode(raw)

    def test_correlated_replies(self):
        ping = Frame(Kind.HEARTBEAT, 2, 42)
        busy = replace(START, kind=Kind.BUSY)
        error = Frame(Kind.ERROR, 2, 42)
        for req, resp in (
            (ping, ping), (START, busy), (START, RESULT), (ACK, DONE),
            (START, error), (ACK, error), (ping, error),
        ):
            self.assertTrue(is_reply(req, resp))
            self.assertFalse(is_reply(req, replace(resp, machine=1)))
            self.assertFalse(is_reply(req, replace(resp, cycle=41)))
        for req, resp in (
            (START, replace(RESULT, mask=255)),
            (ACK, replace(DONE, mask=255)),
            (ACK, replace(DONE, ng=0x06)),
            (ACK, replace(DONE, hold=0)),
            (ACK, replace(DONE, mark=0)),
            (ACK, RESULT), (START, DONE), (busy, error), (ping, busy),
        ):
            self.assertFalse(is_reply(req, resp))


class ReaderTest(unittest.TestCase):
    def test_all_split_points(self):
        stream = START_BYTES + START_BYTES + RESULT_BYTES
        for at in range(len(stream) + 1):
            reader = FrameReader()
            with self.subTest(at=at):
                self.assertEqual(reader.feed(stream[:at]) + reader.feed(stream[at:]), [START, START, RESULT])
                reader.finish()

    def test_truncation_and_desynchronization(self):
        reader = FrameReader()
        self.assertEqual(reader.feed(START_BYTES + START_BYTES[:3]), [START])
        with self.assertRaises(ValueError):
            reader.finish()
        with self.assertRaises(ValueError):
            FrameReader().feed(b"X" + START_BYTES)
        self.assertEqual(FrameReader().feed(START_BYTES), [START])

    def test_socketpair_poll_and_ack(self):
        def receive(sock, reader):
            while chunk := sock.recv(3):
                if frames := reader.feed(chunk):
                    return frames[0]
            self.fail("unexpected EOF")

        plc, pc = socket.socketpair()
        with plc, pc:
            pc.settimeout(2)
            plc.settimeout(2)
            to_pc, to_plc = FrameReader(), FrameReader()
            for request, reply in (
                (START, replace(START, kind=Kind.BUSY)),
                (START, RESULT), (ACK, DONE), (ACK, DONE),
            ):
                plc.sendall(encode(request))
                received = receive(pc, to_pc)
                self.assertEqual(received, request)
                pc.sendall(encode(reply))
                actual = receive(plc, to_plc)
                self.assertEqual(actual, reply)
                self.assertTrue(is_reply(received, actual))
            to_pc.finish()
            to_plc.finish()
