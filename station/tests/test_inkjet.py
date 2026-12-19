"""External-data protocol dated 2024-05-02, sections 2.1–3.3."""

import unittest

from ccl.inkjet import ReplyStream, accepted, field_packet


YES = bytes.fromhex("8B A1 06 00 01 2D")
NO = bytes.fromhex("8B A1 06 00 02 2E")


class InkjetTest(unittest.TestCase):
    def test_single_field_examples(self):
        self.assertEqual(
            field_packet("12345678"), bytes.fromhex("8B A2 0D 00 31 32 33 34 35 36 37 38 2C")
        )
        self.assertEqual(
            field_packet("00a1b2c3d4e5"),
            bytes.fromhex("8B A2 11 00 30 30 61 31 62 32 63 33 64 34 65 35 68"),
        )

    def test_total_size_is_little_endian_and_includes_checksum(self):
        self.assertEqual(field_packet("A" * 507), b"\x8B\xA2\x00\x02" + b"A" * 507 + b"\x6A")

    def test_nonprinting_non_ascii_blank_and_oversized_input(self):
        for value in (None, 123, b"hello", "", "   ", "中文", "A\rB", "C\n", "A\0", "\x7f", "x" * 508):
            with self.subTest(value=value), self.assertRaises(ValueError):
                field_packet(value)

    def test_explicit_success_and_failure(self):
        self.assertIs(accepted(YES), True)
        self.assertIs(accepted(NO), False)

    def test_corrupted_and_foreign_packets(self):
        for index in range(6):
            damaged = bytearray(YES)
            damaged[index] ^= 1
            with self.subTest(index=index), self.assertRaises(ValueError):
                accepted(bytes(damaged))
        for bad in (
            None, "", b"", YES[:5], YES + NO,
            bytes.fromhex("8B A1 06 00 03 2F"),  # valid XOR, wrong command
            bytes.fromhex("8B A1 00 06 01 2D"),  # valid XOR, wrong byte order
            field_packet("A"),
        ):
            with self.subTest(reply=bad), self.assertRaises(ValueError):
                accepted(bad)

    def test_split_and_coalesced_replies_at_every_boundary(self):
        data = YES + NO + YES
        for split in range(len(data) + 1):
            stream = ReplyStream()
            with self.subTest(split=split):
                results = stream.feed(data[:split]) + stream.feed(data[split:])
                self.assertEqual(results, [True, False, True])
                stream.finish()

    def test_byte_by_byte_and_incomplete_eof(self):
        stream = ReplyStream()
        for b in NO[:-1]:
            self.assertEqual(stream.feed(bytes([b])), [])
        self.assertEqual(stream.feed(NO[-1:]), [False])
        self.assertEqual(stream.feed(YES[:5]), [])
        with self.assertRaises(ValueError):
            stream.finish()
        with self.assertRaises(ValueError):
            stream.feed(YES[-1:])

    def test_corrupt_stream_never_scans_forward_for_another_receipt(self):
        for bad in (b"\x00", YES[:4] + b"\x03", NO[:-1] + b"\x00" + YES):
            stream = ReplyStream()
            with self.subTest(data=bad):
                with self.assertRaises(ValueError):
                    stream.feed(bad)
                with self.assertRaises(ValueError):
                    stream.feed(YES)
