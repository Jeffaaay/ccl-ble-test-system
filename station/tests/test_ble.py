"""Synthetic BLE vectors for the v0.5.0 reference format."""

import unittest

from ccl.ble import consensus, decode_mac_address, decode_tag_id, parse_cmp180_response


CORRECTED = bytes.fromhex(
    "01 00 00 00 00 02 13 ff e0 00 0f 1a 0a e5 d4 c3 b2 a1 00 00 00 00 00 00 00 00"
)
RAW = (
    '0,26,"10000000","00000000","00000000","00000000","00000000","01000000",'
    '"11001000","11111111","00000111","00000000","11110000","01011000","01010000",'
    '"10100111","00101011","11000011","01001101","10000101","00000000",'
    '"00000000","00000000","00000000","00000000","00000000","00000000","00000000"'
)


class BleTest(unittest.TestCase):
    def test_reference_frame(self):
        for suffix in ("", "\n", "\r\n"):
            with self.subTest(suffix=suffix):
                corrected = parse_cmp180_response(RAW + suffix)
                self.assertEqual(corrected, CORRECTED)
                self.assertEqual(decode_tag_id(corrected), "00a1b2c3d4e5")
                self.assertEqual(decode_mac_address(corrected), "02:00:00:00:00:01")

    def test_reject_nonzero_status_bad_counts_or_invalid_binary(self):
        for bad in (
            None, "", "4,NAV", "0,0", "8" + RAW[1:], RAW.replace("0,26,", "0,25,"),
            RAW.rsplit(",", 1)[0], RAW + ',"00000000"', RAW[:-1],
            RAW.replace("10000000", "1000000", 1), RAW.replace("10000000", "1000000x", 1),
            RAW + "\n" + RAW,
        ):
            with self.subTest(reply=str(bad)[:20]), self.assertRaises(ValueError):
                parse_cmp180_response(bad)

    def test_only_tag_id_bytes_affect_identity(self):
        frame = bytes(6) + CORRECTED[6:13] + bytes.fromhex("EF CD AB 03 02 00") + bytes(7)
        self.assertEqual(decode_tag_id(frame), "000203abcdef")

    def test_reject_missing_id_incompatible_format_and_bad_length(self):
        for bad in (
            None, "0" * 26, CORRECTED[1:], CORRECTED + b"\0",
            CORRECTED[:13] + bytes(6) + CORRECTED[19:],
        ):
            with self.subTest(frame=bad), self.assertRaises(ValueError):
                decode_tag_id(bad)
        for index in range(6, 13):
            frame = bytearray(CORRECTED)
            frame[index] ^= 1
            with self.subTest(index=index), self.assertRaises(ValueError):
                decode_tag_id(bytes(frame))

    def test_consensus_preserves_leading_zero_and_normalizes_case(self):
        tag = "00abcdeffedc"
        self.assertEqual(consensus([tag, tag.upper(), tag]), tag)

    def test_no_majority_shortcut_or_missing_channels(self):
        tag = "00a1b2c3d4e5"
        for ids in (
            [], [tag] * 2, [tag] * 4, [tag, "00a1b2c3d4e6", tag],
            [tag, tag, None], ["000000000000"] * 3, ["X" * 12] * 3,
            [tag + "\n"] * 3, [tag[1:]] * 3, [tag + "0"] * 3,
        ):
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                consensus(ids)
