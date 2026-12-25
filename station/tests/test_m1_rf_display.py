"""Read-only projection of individually routed CMP180 identification results."""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from ccl.field_results import _matches, _project


class RadioDisplay(TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "report.json"
        self.reading = dict(channel=37, reliability=0, tag_id="00AABBCCDDEE",
                            mac_address="00:11:22:33:AA:BB", nominal_power_dbm=-12.25)
        self.report = dict(machine=1, mode="rf", cycle=24, started="2026-12-23T13:41:00", errors=[],
                           config=dict(diagnostic_id_only=True, rf_ports={"6": "RF2.1", "1": "RF1.4"}),
                           slots={"6":dict(slot=6, seq=2, status="HOLD", port="RF2.1"),
                                  "1":dict(slot=1, seq=1, status="HOLD", port="RF1.4")},
                           events=[dict(seq=2, slots=[6], rf=dict(port="RF2.1", channels=[
                               dict(self.reading, channel=39, tag_id="000000000003"),
                               self.reading, dict(channel=38, reliability=6)])),
                               dict(seq=1, slots=[1], rf=dict(port="RF1.4", channels=[]))])

    def project(self):
        self.path.write_text(json.dumps(self.report), encoding="utf8")
        return _project(self.path, 1, 24, self.report["mode"])["slots"]

    def test_instance_requires_confirmed_port_and_numeric_instance(self):
        rf = self.report["events"][0]["rf"]
        rf.update(instance=2, readback=dict(port="RF2.1", threshold=-32, enpower=0))
        first, other = self.project()
        self.assertEqual(other["instance"], 2)
        self.assertNotIn("instance", first)
        rf["readback"]["port"] = "RF1.4"
        self.assertNotIn("instance", self.project()[1])
        rf["readback"]["port"] = "RF2.1"
        for invalid in (3, "2", True, None):
            rf["instance"] = invalid
            self.assertNotIn("instance", self.project()[1])

    def test_route_error_message_is_specific_and_omits_scpi_reply(self):
        for stage, detail in (("gen", "发生器"), ("catalog", "可用路径"), ("release", "上一组"),
                              ("exit", "退出"), ("single", "单次"), ("state", "测量完成"),
                              ("route", "回读未确认"), ("capture", "采集中断")):
            with self.subTest(stage=stage):
                self.report["rf_error"] = dict(route_stage=stage, instance=2, reason="private",
                                               setup_unverified=True)
                self.path.write_text(json.dumps(self.report), encoding="utf8")
                message = _project(self.path, 1, 24, "rf")["rf_warning"]
                self.assertIn("MEAS2", message)
                self.assertIn(detail, message)
                self.assertIn("待核", message)
                self.assertNotIn("private", message)

    def test_capture_warning_includes_actual_port_after_setup(self):
        self.report["rf_error"] = dict(route_stage="capture", instance=2, port="RF2.1")
        self.path.write_text(json.dumps(self.report), encoding="utf8")
        warning = _project(self.path, 1, 24, "rf")["rf_warning"]
        self.assertIn("RF2.1 · MEAS2 · 采集中断", warning)

    def test_channel_order_address_uncompensated_power_and_missing(self):
        first, other = self.project()
        self.assertEqual(first["rf_channels"], [{"channel": c, "message": "未测"} for c in (37, 38, 39)])
        a, b, c = other["rf_channels"]
        self.assertEqual((a["channel"], a["tag_id"], a["mac_address"], a["nominal_power_dbm"]),
                         (37, "00aabbccddee", "00:11:22:33:aa:bb", -12.25))
        self.assertEqual((b["channel"], b["tag_id"], b["reliability"]), (38, None, 6))
        self.assertEqual(c["tag_id"], "000000000003")
        self.assertEqual(other["status"], "HOLD")
        self.assertIsNone(other["tag_id"])

    def test_wrong_or_ambiguous_route_has_no_channel_details(self):
        report = deepcopy(self.report)
        for change in (dict(seq=1), dict(slots=[7]), dict(rf=dict(port="RF1.4",channels=[self.reading]))):
            with self.subTest(change=change):
                self.report = deepcopy(report)
                self.report["events"][0].update(change)
                self.assertEqual(self.project()[1]["rf_channels"], [])
        self.report = deepcopy(report)
        self.report["events"].append(self.report["events"][0])
        self.assertEqual(self.project()[1]["rf_channels"], [])

    def test_retry_conflict_and_untrusted_fields(self):
        self.reading.update(history=[dict(self.reading, tag_id="000000000005")],
                            raw={"dpayload":"private"}, mac_address="<img>", nominal_power_dbm="bad")
        a = self.project()[1]["rf_channels"][0]
        self.assertTrue(a["conflict"])
        self.assertIsNone(a["mac_address"])
        self.assertIsNone(a["nominal_power_dbm"])
        self.assertNotIn("private", json.dumps(a))
        for change in (dict(reliability=98), dict(reliability=False), dict(tag_id="<script>"),
                       dict(tag_id="000000000000")):
            with self.subTest(change=change):
                self.reading.update(reliability=0, tag_id="00aabbccddee")
                self.reading.update(change)
                self.assertIsNone(self.project()[1]["rf_channels"][0]["tag_id"])

    def test_empty_payload_and_trigger_timeout_are_distinct_in_all_rf_views(self):
        self.reading.update(tag_id="", raw={"dpayload": "0,0"}, outcome="FAIL_NO_SIGNAL")
        self.report["slots"]["6"]["reason"] = "同批不同槽位读到相同 ID，请检查串读"
        for mode, identify, background in (("rf", True, False), ("rf", True, True),
                                           ("rf", False, False), ("combined", False, False)):
            with self.subTest(mode=mode, identify=identify, background=background):
                self.report["config"]["diagnostic_id_only"] = identify
                self.report.update(mode=mode, background_scan=background)
                slot = self.project()[1]
                self.assertIn("相同 ID", slot["reason"])
                a, b, c = slot["rf_channels"]
                self.assertEqual((a["message"], a["reliability"], a["nominal_power_dbm"]),
                                 ("已触发但无有效广播（码 0）", 0, -12.25))
                self.assertIsNone(a["tag_id"])
                self.assertEqual(b["message"], "未触发（码 6）")
                self.assertEqual(c["message"], "已读码（码 0）")
                self.assertNotIn("dpayload", json.dumps(slot))

    def test_skipped_channel_is_not_a_trigger_timeout_or_a_success(self):
        self.report["events"][0]["rf"]["channels"] = [
            dict(channel=37, reliability=6), dict(channel=38, reliability=None)]
        a, b, c = self.project()[1]["rf_channels"]
        self.assertEqual(a["message"], "未触发（码 6）")
        self.assertEqual(b["message"], "可靠性码缺失")
        self.assertEqual(c, dict(channel=39, message="未测"))

    def test_warning_without_power_does_not_display_a_stale_id(self):
        self.reading.update(reliability=99, power_unavailable=True, reason="未测到",
                            temperature_diagnostic=dict(tag_id="f21ef715cf9a"))
        c = self.project()[1]["rf_channels"][0]
        self.assertTrue(c["power_unavailable"])
        self.assertIn("码 99 诊断", c["message"])
        self.assertIn("未测到", c["message"])
        self.assertEqual((c["temperature_ids"], c["tag_id"], c["nominal_power_dbm"]), ([], None, None))
        self.assertNotIn("f21ef715cf9a", json.dumps(c))

    def test_invalid_measurement_is_not_described_as_an_empty_advertisement(self):
        self.reading.update(nominal_power_dbm=None, tag_id="", raw={"pvtime": "0,NAV,NAV,NAV,NAV,NAV"})
        self.assertEqual(self.project()[1]["rf_channels"][0]["message"], "未测到（码 0）")
        self.reading.update(reliability=98, tag_id="f21ef715cf9a", reference_only={"raw": "private"})
        channel = self.project()[1]["rf_channels"][0]
        self.assertEqual(channel["message"], "读数无效（码 98）")
        self.assertNotIn("private", json.dumps(channel))

    def interrupted_report(self):
        self.report.update(mode="combined", errors=["CMP180Error 操作超出时限"])
        self.report["config"].pop("diagnostic_id_only")
        self.report["events"] = [self.report["events"][1], dict(
            slots=[6], seq=2, acquisition_error="CMP180 采集失败，CMP180Error 操作超出时限")]
        self.report["slots"]["6"] = dict(slot=6, status="HOLD", reason="本批未完成，请核实接线和设备状态")
        self.report["rf_error"] = dict(
            status="HOLD", port="RF2.1", requested={"port": "RF2.1"}, readback={"port": "RF2.1"},
            reason="CMP180 操作超出时限", channels=[dict(channel=37, reliability=6),
                                               dict(channel=38, history=[dict(raw={})])])

    def test_interrupted_combined_reports_only_confirmed_channel_codes(self):
        self.interrupted_report()
        slot = self.project()[1]
        self.assertEqual((slot["port"], slot["status"], slot["tag_id"]), ("RF2.1", "HOLD", None))
        self.assertTrue(slot["rf_interrupted"])
        self.assertEqual([c["message"] for c in slot["rf_channels"]],
                         ["未触发（码 6）", "采集中断，未测到", "未测"])
        self.report["rf_error"]["channels"] = [
            self.reading,
            dict(channel=38, reliability=99, temperature_diagnostic={"tag_id": "112233445566"}),
            dict(channel=39, history=[dict(reliability=6), dict(raw={})])]
        self.report["slots"]["6"].update(rf_duplicate=True, reason="广播重复，请核查串读或旧数据")
        slot = self.project()[1]
        self.assertEqual([c["reliability"] for c in slot["rf_channels"]], [0, 99, 6])
        self.assertIn("广播重复", slot["reason"])
        for restricted in ("00aabbccddee", "112233445566", "00:11:22", "-12.25", "已读码"):
            self.assertNotIn(restricted, json.dumps(slot, ensure_ascii=False).lower())

    def test_interrupted_details_require_unambiguous_slot_and_port(self):
        self.interrupted_report()
        error = self.report["rf_error"]
        for change in (dict(port="RF1.4"), dict(requested={"port":"RF1.4"}),
                       dict(readback={}), dict(readback={"port":"RF1.4"})):
            with self.subTest(change=change):
                self.report["rf_error"] = error | change
                self.assertEqual(self.project()[1]["rf_channels"], [])
        self.report["rf_error"] = error
        event = self.report["events"][-1]
        for change in (dict(acquisition_error=""), dict(acquisition_error="JS320 采集失败"),
                       dict(seq=1), dict(slots=[7]), dict(slots=[6,1]), dict(rf={})):
            with self.subTest(change=change):
                self.report["events"][-1] = event | change
                self.assertEqual(self.project()[1]["rf_channels"], [])

    def test_full_diagnostic_shows_temperature_instead_of_cabling_error(self):
        from ccl.diagnostic import check_readings
        self.reading.update(reliability=99, tag_id="", temperature_diagnostic=dict(tag_id="f21ef715cf9a"))
        with self.assertRaisesRegex(ValueError, "槽 6 频道 37 温度告警 99，诊断 ID f21ef715cf9a"):
            check_readings(self.report, 1, "identify", [6])
        self.reading["temperature_diagnostic"] = {}
        with self.assertRaisesRegex(ValueError, "温度告警 99，诊断 ID 未读到"):
            check_readings(self.report, 1, "identify", [6])

    def test_temperature_id_is_diagnostic_only_in_all_three_modes(self):
        warning = dict(self.reading, reliability=99, tag_id="",
                       temperature_diagnostic=dict(tag_id="F21EF715CF9A", nominal_power_dbm=-7, raw="private"))
        self.reading.update(warning, history=[warning])
        for mode, identify in (("rf", True), ("rf", False), ("combined", False)):
            with self.subTest(mode=mode, identify=identify):
                self.report["config"]["diagnostic_id_only"] = identify
                self.report["mode"] = mode
                slot = self.project()[1]
                channel = slot["rf_channels"][0]
                self.assertEqual(channel["temperature_ids"], ["f21ef715cf9a"])
                self.assertEqual((channel["reliability"], channel["tag_id"], channel["nominal_power_dbm"]),
                                 (99, None, None))
                self.assertEqual((slot["status"], slot["tag_id"]), ("HOLD", None))
                self.assertFalse(_matches(slot, "f21ef715cf9a"))
                self.assertNotIn("private", json.dumps(slot))

    def test_temperature_retry_is_not_a_conflict_and_old_reports_have_no_diagnostic_id(self):
        self.reading["history"] = [dict(reliability=99, temperature_diagnostic=dict(tag_id="112233445566"))]
        channel = self.project()[1]["rf_channels"][0]
        self.assertEqual(channel["temperature_ids"], ["112233445566"])
        self.assertEqual(channel["tag_id"], "00aabbccddee")
        self.assertFalse(channel["conflict"])
        self.reading.update(reliability=99, history=[])
        for fields in (None, "bad", {"tag_id": "000000000000"}, {"tag_id": "<script>"}):
            if fields is not None:
                self.reading["temperature_diagnostic"] = fields
            channel = self.project()[1]["rf_channels"][0]
            self.assertEqual(channel["temperature_ids"], [])
            self.assertIsNone(channel["tag_id"])
