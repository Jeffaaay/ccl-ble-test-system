from unittest import TestCase
from unittest.mock import Mock

from ccl.diagnostic import identity


class HpIdentityTests(TestCase):
    def query(self, *chunks):
        sock = Mock()
        sock.recv.side_effect = chunks
        try:
            return identity(sock, "HP3561", "")
        finally:
            sock.sendall.assert_called_once_with(b"*IDN?\n")

    def test_numeric_model_in_field_reply(self):
        self.assertEqual(self.query(b"Hopetech,3561,V4.2.1\r\n"), "Hopetech,3561,V4.2.1")
        self.assertEqual(self.query(b"HOPETECH,35", b"61,V4.12.3\n"), "HOPETECH,3561,V4.12.3")

    def test_existing_model_names(self):
        for model in ("HP3561", "HP3561-12H", "HP3561H-12H"):
            with self.subTest(model=model):
                reply = f"Hopetech,{model},TEST,1.0"
                self.assertEqual(self.query((reply + "\r\n").encode()), reply)

    def test_reject_ambiguous_or_malformed_identity(self):
        for reply in (
            "3561", "3561,V4.2.1", "Other,3561,V4.2.1", "NotHopetech,3561,V4.2.1",
            "Hopetech,35610,V4.2.1", "Hopetech,3561A,V4.2.1", "Hopetech,3561-24H,V4.2.1",
            "Hopetech,HP3561-24H,V4.2.1", "Hopetech,3561", "Hopetech,3561,4.2.1",
            "Hopetech,3561,V4.2", "Hopetech,3561,V4x2x1", "Hopetech,3561,V4.2.1beta",
            "Hopetech,3561,V4.2.1,extra", "Hopetech,3561,V4.2.1\nextra",
        ):
            with self.subTest(reply=reply), self.assertRaises(ValueError):
                self.query((reply + "\n").encode())
