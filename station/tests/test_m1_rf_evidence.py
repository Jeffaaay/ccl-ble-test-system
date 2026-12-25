from copy import deepcopy
from threading import Lock
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from ccl import m1_inspection, m1_line, m1_live, m1_rf_evidence
from ccl.m1_store import Store
from test_cmp180_live import GOOD, MOD
import test_m1_inspection as fixture


REASON = "广播重复，请核查串读或旧数据"


def packet(tag, mac, counter=1):
    return (mac.to_bytes(6, "little") + bytes.fromhex("13 ff e0 00 0f 1a 0a")
            + tag.to_bytes(6, "little") + counter.to_bytes(2, "big") + bytes(5))


def reply(data, code=0):
    return f"{code},26," + ",".join('"' + f"{b:08b}"[::-1] + '"' for b in data)


def capture(tag, mac, counter=1):
    return GOOD, MOD, reply(packet(tag, mac, counter))


def report_for(*channels):
    return dict(slots={i: dict(slot=i, reason="正常", status="OK") for i in range(1, len(channels) + 1)},
                events=[dict(slots=[i], rf=dict(channels=items)) for i, items in enumerate(channels, 1)])


class Evidence(TestCase):
    def test_history_only_temperature_and_multiple_related_slots(self):
        a = dict(reliability=0, raw={"dpayload": reply(packet(1, 11))})
        b = dict(reliability=99, raw={"dpayload": reply(packet(2, 11, 2), 99)})
        c = dict(reliability=0, corrected_hex=packet(3, 33).hex())
        d = dict(reliability=99, temperature_diagnostic={"corrected_hex": packet(4, 33).hex()})
        e = dict(reliability=0, raw={"dpayload": reply(packet(5, 55))})
        report = report_for([dict(a, history=[a, a])], [dict(c, history=[b, c])], [d], [e, e])
        events = deepcopy(report["events"])
        m1_rf_evidence.mark_duplicates(report)
        self.assertEqual(report["events"], events)
        self.assertEqual([s["status"] for s in report["slots"].values()], ["HOLD"] * 3 + ["OK"])
        self.assertEqual([s["reason"] for s in report["slots"].values()], [REASON] * 3 + ["正常"])

    def test_zero_address_in_a_complete_packet_is_not_exempt_from_duplicate_review(self):
        a = dict(reliability=0, raw={"dpayload": reply(packet(1, 0))})
        b = dict(reliability=99, raw={"dpayload": reply(packet(1, 0), 99)})
        c = dict(reliability=0, raw={"dpayload": reply(packet(2, 0))})
        report = report_for([a], [b], [c])
        m1_rf_evidence.mark_duplicates(report)
        self.assertEqual([s["status"] for s in report["slots"].values()], ["HOLD"] * 3)

    def test_well_formed_26_bytes_without_ccl_tag_id_still_match(self):
        data = bytes(13) + bytes(range(13))
        a = dict(reliability=0, raw={"dpayload": reply(data)})
        b = dict(reliability=99, raw={"dpayload": reply(data, 99)})
        report = report_for([a], [b])
        m1_rf_evidence.mark_duplicates(report)
        self.assertEqual([s["reason"] for s in report["slots"].values()], [REASON, REASON])

    def test_completed_attempt_in_port_error_still_matches(self):
        a = dict(reliability=0, raw={"dpayload": reply(packet(1, 11))})
        report = report_for([a], [])
        report["events"][-1].pop("rf")
        report["rf_error"] = dict(channels=[dict(channel=37, history=[a]), dict(channel=38, history=[])])
        m1_rf_evidence.mark_duplicates(report)
        self.assertEqual([s["reason"] for s in report["slots"].values()], [REASON, REASON])

    def test_board_safety_warning_takes_priority(self):
        a = dict(reliability=0, raw={"dpayload": reply(packet(1, 11))})
        report = report_for([a], [a])
        report["events"][1]["off_confirmed"] = False
        report["slots"][2].update(status="HOLD", reason="关断未确认")
        m1_rf_evidence.mark_duplicates(report)
        self.assertEqual([s["reason"] for s in report["slots"].values()], [REASON, "关断未确认"])
        self.assertTrue(all(s["rf_duplicate"] and s["status"] == "HOLD" for s in report["slots"].values()))

    def test_mac_without_frame_and_explicit_invalid_frame_are_distinct(self):
        parsed = dict(reliability=0, mac_address="01:02:03:04:05:AF")
        packet_data = dict(reliability=99, raw={"dpayload": reply(packet(9, 0x0102030405af), 99)})
        diagnostic = dict(reliability=99, temperature_diagnostic={"mac_address": "01:02:03:04:05:af"})
        invalid = dict(parsed, raw={"dpayload": "0,0"})
        report = report_for([parsed], [packet_data], [diagnostic], [invalid])
        m1_rf_evidence.mark_duplicates(report)
        self.assertEqual([s["status"] for s in report["slots"].values()], ["HOLD"] * 3 + ["OK"])

    def test_no_evidence_from_bad_frames_placeholders_or_other_codes(self):
        a = packet(1, 11)
        valid = dict(reliability=0, raw={"dpayload": reply(a)})
        rejected = [dict(reliability=0, raw={"dpayload": raw}) for raw in (
            "0,0", "0,NAV", "99,INV", reply(a[:-1]),
            reply(a[:-1]).replace("0,26,", "0,25,"), reply(a, 98))]
        rejected.extend([dict(valid, reliability=98), dict(reliability=6), dict(reliability=99)])
        report = report_for([valid, valid], rejected, rejected)
        before = deepcopy(report)
        m1_rf_evidence.mark_duplicates(report)
        self.assertEqual(report, before)


class LineEvidence(TestCase):
    def setUp(self):
        self.bench = fixture.Inspection()
        self.addCleanup(self.bench.doCleanups)
        self.bench.setUp()
        self.bench.radio.captures = [capture(n, n + 10) for n in range(1, 9) for _ in range(3)]

    def test_manual_identify_with_background_preserves_duplicate(self):
        b = self.bench
        b.radio.captures[3:6] = [capture(2, 11, 10)] * 3
        cfg = dict(b.cfg, diagnostic_id_only=True, attenuation_db=dict.fromkeys("12345678", 0))
        with b.instruments():
            m1_live.execute(cfg, "rf", [3, 4], 31, b.panel.root,
                            background_ref=dict(cycle=1, ids=["000000000001"], slots=[3]))
        report = fixture.read(next(b.panel.root.glob("*/report.json")))
        self.assertFalse(report["errors"])
        self.assertEqual(report["slots"]["3"]["background_hits"], ["000000000001"])
        self.assertEqual([s["reason"] for s in report["slots"].values()], [REASON, REASON])

    def test_manual_combined_same_mac_different_ids_and_safety_priority(self):
        b = self.bench
        b.config["manual"] = True
        b.radio.captures[6:9] = [capture(3, 11, 8)] * 3
        rows = m1_line.measurement_results(b.scan(), b.config)
        self.assertEqual([r["slot"] for r in rows if r["status"] == "HOLD"], [1, 3])
        self.assertEqual([rows[i]["reason"] for i in (0, 2)], [REASON, REASON])
        self.assertEqual(rows[1]["status"], "PASS")
        part = b.report["slots"]["3"]
        self.assertEqual((part["status"], part["reason"]), ("HOLD", REASON))
        event = dict(b.report["events"][0], off_confirmed=False)
        m1_inspection._decide(rows[0], part, event, b.report["config"], b.config)
        rows[2]["tag_id"] = rows[0]["tag_id"]
        final = m1_line.measurement_results(rows, b.config)
        self.assertIn("关断", final[0]["reason"])
        self.assertEqual(final[2]["reason"], REASON)

    def test_plc_repeated_99_frame_blocks_release_print_and_ack(self):
        b = self.bench
        b.config.update(manual=False, print_enabled=True)
        b.radio.captures[:3] = [("99" + GOOD[1:], MOD, reply(packet(2, 12), 99))] * 3
        store = Store(b.panel.results / "Machine1_Inspection")
        store.begin("start-1", 21, b.config)
        controller = SimpleNamespace(store=store, stop=b.stop, printer=Mock(), _disarm=Mock(),
                                     desk=SimpleNamespace(panel=b.panel, operation_lock=Lock()))
        with b.instruments():
            m1_line.Line.collect(controller, "start-1", 21, b.config)
        batch = store.batch("start-1")
        answer = m1_line.response(batch)
        self.assertEqual((answer["state"], answer["hold"]), ("HOLD", [1, 2]))
        self.assertNotIn("results", answer)
        self.assertEqual(batch["rows"][0]["tag_id"], "")
        self.assertEqual(batch["rows"][1]["tag_id"], "000000000002")
        for row in batch["rows"][:2]:
            self.assertEqual((row["reason"], row["code"], row["print_value"]), (REASON, None, None))
        controller.printer.send_batch.assert_not_called()
        controller._disarm.assert_called_once()
        with self.assertRaises(ValueError):
            store.ack("start-1", [1] * 8)

    def test_plc_retry_does_not_hide_a_previous_address_match(self):
        b = self.bench
        b.config["manual"] = False
        other_format = packet(91, 12)[:6] + bytes(20)
        b.radio.captures.insert(0, (GOOD, MOD, reply(other_format)))
        rows = m1_line.measurement_results(b.scan(), b.config)
        self.assertEqual(rows[0]["tag_id"], "000000000001")
        self.assertEqual(b.report["events"][0]["rf"]["channels"][0]["attempts"], 2)
        self.assertEqual([r["slot"] for r in rows if r["status"] == "HOLD"], [1, 2])
        self.assertEqual([r["reason"] for r in rows[:2]], [REASON, REASON])

    def test_later_acquisition_failure_does_not_remove_existing_duplicate(self):
        b = self.bench
        b.config["manual"] = False
        b.radio.captures[3:6] = b.radio.captures[:3]
        measure = m1_live.CMP180.measure

        def fail_third(device, port, **kwargs):
            if port == "RF1.3":
                raise TimeoutError("RF timeout")
            return measure(device, port, **kwargs)

        with patch.object(m1_live.CMP180, "measure", fail_third):
            rows = m1_line.measurement_results(b.scan(), b.config)
        self.assertIn("RF timeout", b.report["acquisition_error"])
        self.assertEqual([r["reason"] for r in rows[:2]], [REASON, REASON])
        self.assertTrue(all(r["status"] == "HOLD" and r["code"] is None for r in rows))
