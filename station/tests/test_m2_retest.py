"""Single-batch M2 retest through the local workbench, scanner, PLC and HP3561 emulator."""

import json
from unittest import TestCase

from websockets.sync.client import connect

import test_m2_line as paired
import test_scan_tcp as scan


PAIRS = b"".join(f"A{i},B{i}\r\n".encode() for i in range(1, 9))


class Retest(TestCase):
    serve = scan.ScanTcp.serve
    get = scan.ScanTcp.get
    action = scan.ScanTcp.action
    listen = scan.ScanTcp.listen
    await_scan = scan.ScanTcp.await_scan
    connect_scan = scan.ScanTcp.connect_scan
    gun = scan.ScanTcp.gun
    await_connection = scan.ScanTcp.await_connection
    attach = scan.ScanTcp.attach
    exchange = scan.ScanTcp.exchange
    ask = scan.ScanTcp.ask

    def setUp(self):
        scan.ScanTcp.setUp(self)
        self.config.update(r_min=0, r_max=11)

    def connect(self, pairs=PAIRS):
        self.listen()
        gun = self.gun()
        self.exchange(gun, pairs, scan.OK * pairs.count(b"\n"))
        return gun, self.attach(arm=False)

    def authorize(self, status=200, **changes):
        self.state = self.get("state")
        gw = self.state["gateway"]
        data = dict(session=gw.get("session") or gw.get("plc_connection"), queue_version=self.state["queue_version"])
        self.action("arm_retest", status, **(data | changes))
        if status == 200:
            self.assertTrue(self.state["armed"])
            self.assertTrue(self.state["retest_armed"])

    def assert_locked(self, plc):
        self.state = self.get("state")
        self.assertFalse(self.state["armed"])
        self.assertFalse(self.state["retest_armed"])
        self.exchange(plc, b"1", b"LOCK")

    def test_only_confirmed_eight_skip_history_and_send_restores_normal_check(self):
        gun, plc = self.connect()
        self.action("arm", session=self.state["gateway"]["session"])
        self.exchange(plc, b"1", b"00000000")
        self.action("disarm")
        self.exchange(gun, PAIRS, scan.OK * 8)
        self.authorize()
        selected = {r["scan_id"] for r in self.state["pending"]}
        self.exchange(gun, PAIRS, scan.OK * 8)
        self.hp.data = paired.scan(1)
        self.exchange(plc, b"1", b"00000000")
        self.assertFalse(self.get("state")["armed"])
        self.exchange(plc, b"ACK11111111", b"ERR")
        self.exchange(plc, b"ACK00000000", b"ACK")
        self.exchange(plc, b"ACK11111111", b"ERR")
        self.exchange(plc, b"ACK00000000", b"ACK")
        self.assert_locked(plc)
        latest = self.state["latest"]
        self.assertTrue(latest["retest"])
        self.assertEqual(latest["state"], "ACK")
        self.assertEqual({r["scan_id"] for r in latest["rows"]}, selected)
        self.assertEqual(self.state["waiting"], 8)
        self.assertEqual(self.state["stats"]["passed"], 8)
        self.assertEqual(self.hp.commands, paired.HP_COMMANDS * 2)
        path, = self.desk.panel.root.glob(f"M2-{latest['cycle']}-*/report.json")
        self.assertTrue(json.loads(path.read_text(encoding="utf8"))["retest"])
        self.hp.data = paired.scan(2)
        self.action("arm", session=self.state["gateway"]["session"])
        self.exchange(plc, b"1", b"11111111")
        current = self.get("state")
        self.assertTrue(current["armed"])
        self.assertFalse(current["latest"].get("retest"))
        self.assertTrue(all("二维码重复" in row["reason"] for row in current["latest"]["rows"]))
        self.assertEqual(self.hp.commands, paired.HP_COMMANDS * 3)

    def test_retest_keeps_code_checks_legacy_mark_and_electrical_limits(self):
        pairs = PAIRS.replace(b"A1,B1", b"NoRead").replace(b"A8,B8", b"B2,A2")
        _, plc = self.connect(pairs)
        key = self.state["pending"][2]["scan_id"]
        with self.desk.line.store._db(write=True) as db:
            db.execute("INSERT INTO battery_marks VALUES (?,?)", (key, "2026-12-23T12:00:00+08:00"))
        self.hp.data = (paired.scan().replace(b"+3.100E+0,05", b"+3.300E+0,05")
                        .replace(b"+4.000E-3", b"+1.000E+10")
                        .replace(b"+3.000E-3", b"+11.000E-3"))
        self.authorize()
        self.exchange(plc, b"1", b"11111101")
        self.assert_locked(plc)
        reasons = ("重复", "未识别", "缺电池", "电压", "测量失败", "内阻", "合格", "重复")
        for reason, row in zip(reasons, self.state["latest"]["rows"], strict=True):
            self.assertIn(reason, row["reason"])

    def test_complete_invalid_readings_fail_but_malformed_response_holds(self):
        _, plc = self.connect(PAIRS * 2)
        self.hp.data = paired.scan().replace(b"+3.100E+0", b"+1.000E+10")
        self.authorize()
        self.exchange(plc, b"1", b"11111111")
        self.assert_locked(plc)
        self.assertIn("八路均无有效读数", self.state["hp_warning"])
        self.authorize()
        self.hp.data = self.hp.data.replace(b",06", b",07")
        self.exchange(plc, b"1", b"HOLD")
        self.assert_locked(plc)
        latest = self.state["latest"]
        self.assertTrue(latest["retest"])
        self.assertTrue(all(r["status"] == "HOLD" and r["code"] is None for r in latest["rows"]))
        self.action("ack", trigger_id=latest["trigger_id"])
        self.assert_locked(plc)

    def test_retest_does_not_bypass_stale_meter_response(self):
        _, plc = self.connect(PAIRS * 2)
        self.action("arm", session=self.state["gateway"]["session"])
        self.exchange(plc, b"1", b"00000000")
        self.action("disarm")
        self.authorize()
        self.exchange(plc, b"1", b"HOLD")
        self.assert_locked(plc)
        self.assertTrue(all("重复" in r["reason"] for r in self.state["latest"]["rows"]))
        self.assertEqual(self.hp.commands, paired.HP_COMMANDS * 2)

    def test_rejects_incomplete_stale_and_already_armed_but_accepts_after_send(self):
        gun, plc = self.connect(b"A1,B1\r\n")
        self.authorize(400)
        self.exchange(gun, PAIRS.split(b"\n", 1)[1], scan.OK * 7)
        old = self.get("state")["queue_version"]
        self.exchange(gun, PAIRS, scan.OK * 8)
        for change in (dict(queue_version=old), dict(queue_version=None), dict(stamp="old"),
                       dict(session="other"), dict(confirmed=False)):
            with self.subTest(change=change):
                self.authorize(400, **change)
                self.assert_locked(plc)
        self.assertFalse(self.hp.commands)
        self.action("arm", session=self.state["gateway"]["session"])
        self.authorize(400)
        self.exchange(plc, b"1", b"00000000")
        self.action("disarm")
        self.authorize()
        self.action("disarm")
        self.assert_locked(plc)
        self.assertEqual(self.state["waiting"], 8)

    def test_revoked_or_disconnected_retest_cannot_carry_over(self):
        _, plc = self.connect()
        self.authorize()
        self.action("disarm")
        self.assert_locked(plc)
        self.authorize()
        plc.close()
        self.await_connection(False)
        self.assertFalse(self.state["retest_armed"])
        replacement = self.attach(arm=False)
        self.assert_locked(replacement)
        self.assertFalse(self.hp.commands)
        self.action("arm", session=self.state["gateway"]["session"])
        self.exchange(replacement, b"1", b"00000000")
        self.assertFalse(self.get("state")["latest"].get("retest"))

    def test_binary_reconnect_never_replays_sent_result_and_requires_new_authorization(self):
        self.config["plc_protocol"] = "tcp_binary"
        _, plc = self.connect(PAIRS * 2)
        self.authorize()
        self.exchange(plc, b"\x01", bytes(8))
        self.assertFalse(self.get("state")["armed"])
        plc.close()
        self.await_connection(False)
        replacement = self.attach(arm=False)
        self.exchange(replacement, b"ACK" + bytes(8), b"ERR")
        self.exchange(replacement, b"\x01", b"LOCK")
        self.assertEqual(self.get("state")["waiting"], 8)
        self.assertEqual(self.hp.commands, paired.HP_COMMANDS)
        self.authorize()
        self.hp.data = paired.scan(1).replace(b"+9.000E-3", b"+11.000E-3")
        self.exchange(replacement, b"\x01", bytes([1] + [0] * 7))
        self.exchange(replacement, b"\x01", b"LOCK")
        self.assertEqual(self.get("state")["waiting"], 0)
        self.assertEqual(self.hp.commands, paired.HP_COMMANDS * 2)

    def test_unsent_retest_blocks_reconnect_until_local_reset(self):
        _, plc = self.connect(PAIRS * 2)
        ids = [r["scan_id"] for r in self.state["pending"]]
        store = self.desk.line.store
        store.reserve("single.old", 1, self.config, self.config["order"], retest_ids=ids,
                      plc_protocol="tcp", plc_ip=self.config["plc_ip"])
        store.finish("single.old", [dict(slot=s, volts=3.1, mohm=4, status="PASS", code=0, reason="合格")
                                    for s in range(1, 9)])
        plc.close()
        self.await_connection(False)
        replacement = self.attach(arm=False)
        self.authorize(400)
        self.action("arm", 400, session=self.state["gateway"]["session"])
        self.exchange(replacement, b"ACK00000000", b"ERR")
        self.assert_locked(replacement)
        self.assertEqual(self.state["latest"]["state"], "DONE")
        self.assertEqual(self.state["waiting"], 8)
        self.assertFalse(self.hp.commands)
        self.action("ack", trigger_id="single.old")
        self.authorize()
        self.hp.data = paired.scan().replace(b"+6.000E-3", b"+11.000E-3")
        self.exchange(replacement, b"1", b"00100000")
        self.assert_locked(replacement)
        self.assertEqual(self.state["waiting"], 0)
        self.assertEqual(self.hp.commands, paired.HP_COMMANDS)

    def test_websocket_authorization_is_bound_to_the_connected_plc(self):
        self.config.update(plc_protocol="ws", plc_ip="")
        self.listen()
        self.exchange(self.gun(), PAIRS * 2, scan.OK * 16)
        self.authorize(400)
        url = f"ws://127.0.0.1:{self.config['port']}/plc"
        headers = {"Authorization": "Bearer " + self.state["gateway"]["plc_token"]}
        with connect(url, proxy=None, additional_headers=headers, close_timeout=1):
            self.authorize()
            old = self.state["gateway"]["plc_connection"]
        with connect(url, proxy=None, additional_headers=headers, close_timeout=1) as plc:
            self.ask(plc, False, trigger_id="stale", trigger=1)
            self.authorize(400, session=old)
            self.assertFalse(self.hp.commands)
            self.authorize()
            reply = self.ask(plc, trigger_id="retest", trigger=1)
            self.assertEqual(reply["results"], [0] * 8)
            self.assertFalse(self.get("state")["armed"])
            self.assertEqual(self.ask(plc, trigger_id="retest", trigger=1)["state"], "ACK")
            self.assertEqual(self.ask(plc, trigger_id="retest", ack=[0] * 8)["state"], "ACK")
            self.ask(plc, False, trigger_id="next", trigger=1)
            self.assertFalse(self.get("state")["armed"])
            self.assertEqual(self.get("state")["waiting"], 8)
            self.assertEqual(self.hp.commands, paired.HP_COMMANDS)
