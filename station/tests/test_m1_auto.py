"""Automatic production of machine 1: real loopback PLC stream, workbench HTTP actions, synthetic readings."""

from socket import create_connection
from threading import Thread
from time import monotonic, sleep
from unittest import TestCase
from unittest.mock import patch

from ccl import desk, m1_line
import test_m1_line as ws
import test_m1_tcp as tcp

LOCAL, TEXT = tcp.LOCAL, tcp.TEXT


class AutoProduction(TestCase):
    api = ws.Workbench.api
    act = ws.Workbench.act
    expect = tcp.TcpWorkbench.expect
    exchange = tcp.TcpWorkbench.exchange

    def setUp(self):
        self.enterContext(patch.object(m1_line, "AUTO_RETRY_S", .05))
        self.reachable = True
        self.probed = []
        ws.Workbench.setUp(self)
        self.config.update(plc_protocol="tcp", plc_ip=LOCAL, auto_production=True)

    def start(self, produce=False):
        self.d = desk.Desk(self.root, "test", produce=produce)
        if self.d.line:
            self.d.line.probe = self.probe
        Thread(target=self.d.serve_forever, args=(.01,), daemon=True).start()
        self.addCleanup(self.d.server_close)
        self.addCleanup(self.d.shutdown)
        self.state = self.api("state")
        self.d.line.probe = self.probe

    def probe(self, host, port):
        self.probed.append((host, port))
        return self.reachable

    def restart(self, produce=True):
        self.d.shutdown()
        self.d.server_close()
        self.start(produce)

    def until(self, test, text, seconds=4):
        deadline = monotonic() + seconds
        while True:
            self.state = self.api("state")
            if test(self.state):
                return self.state
            if monotonic() > deadline:
                self.fail(f"{text}: {self.state['message']} / {self.state['auto']}")
            sleep(.02)

    def enable(self, **extra):
        self.act("save", config=dict(self.config, **extra))
        self.act("auto_start")
        self.assertTrue(self.state["auto"]["active"])

    def client(self):
        return self.enterContext(create_connection((LOCAL, self.config["port"]), timeout=4))

    def armed(self):
        return self.until(lambda s: s["armed"], "not authorised")

    def interrupt_send(self, plc):
        gw = self.d.line.gateway
        def interrupt(gateway, reply, send):
            self.d.line.deliver(gateway, reply, lambda allowed: send(False))
        with patch.object(gw, "_deliver", interrupt):
            plc.sendall(b"1")
            self.until(lambda s: s["pending"] and not s["armed"], "missing pending batch")
            tcp.TcpWorkbench.quiet(self, plc)

    def batch(self, plc):
        self.exchange(plc, b"1", TEXT)
        self.assertIsNone(self.api("state")["pending"])

    def test_off_by_default_and_old_settings_files_stay_off(self):
        self.assertIs(self.state["config"]["auto_production"], False)
        self.assertEqual(self.state["auto"]["enabled"], False)
        valid = dict(m1_line.DEFAULT, plc_ip=LOCAL)
        self.assertEqual(m1_line.validate_config(dict(valid), required=False), valid)
        old = {k: v for k, v in valid.items() if k not in m1_line.AUTO_DEFAULT}
        self.assertEqual({k: m1_line.validate_config(dict(old), required=False)[k] for k in m1_line.AUTO_DEFAULT},
                         m1_line.AUTO_DEFAULT)
        for bad in (dict(auto_production=1), dict(auto_print="yes"), dict(auto_production=False, auto_print=True)):
            with self.assertRaisesRegex(ValueError, "自动"):
                m1_line.validate_config(dict(valid, **bad), required=False)
        self.act("auto_start", 400)

    def test_production_entry_does_nothing_until_enabled_in_the_settings(self):
        self.act("save", config=dict(self.config, auto_production=False))
        self.restart()
        self.assertTrue(self.d.produce)
        sleep(.6)
        state = self.api("state")
        self.assertFalse(state["gateway"]["running"])
        self.assertFalse(state["armed"])
        self.assertEqual((state["auto"]["enabled"], state["auto"]["active"]), (False, False))
        self.assertEqual(self.probed, [])

    def test_changed_wiring_needs_a_fresh_save_before_production(self):
        self.act("save", config=self.config)
        cfg = desk.read(self.root, desk.M1)
        ports = cfg["rf_ports"]
        ports["1"], ports["2"] = ports["2"], ports["1"]
        (self.root / desk.M1).write_bytes(desk.encode(cfg))
        self.restart()
        self.until(lambda s: "接线表" in s["auto"]["note"], "wiring change was missed", seconds=1)
        self.assertFalse(self.state["gateway"]["running"])
        self.assertEqual(self.probed, [])
        self.act("save", config=self.state["config"])
        self.act("auto_start")
        self.until(lambda s: s["gateway"]["running"], "service not opened")

    def test_auto_ws_waits_for_a_connected_plc_and_withdraws_on_disconnect(self):
        self.enable(plc_protocol="ws", plc_ip="")
        self.until(lambda s: s["gateway"]["running"], "service not opened")
        self.assertFalse(self.state["armed"])
        client = ws.Workbench.peer(self, "plc")
        self.armed()
        client.close()
        self.until(lambda s: not s["gateway"]["plc"] and not s["armed"], "stale authorisation", seconds=1)

    def test_production_entry_opens_the_service_authorises_and_keeps_running(self):
        self.act("save", config=self.config)
        self.restart()
        self.until(lambda s: s["gateway"]["running"], "service not opened")
        self.assertFalse(self.state["armed"])
        self.assertIn("等待 PLC 连接", self.state["message"])
        self.assertEqual(self.probed[0], ("192.0.2.1", 5025))
        plc = self.client()
        self.armed()
        self.assertEqual(self.state["auto"], dict(self.state["auto"], enabled=True, active=True, hold="", note="",
                                                  launched=True, instrument=True))
        self.assertFalse(self.state["print_enabled"])
        for _ in range(3):
            self.batch(plc)
        self.assertEqual(self.measure.call_count, 3)
        self.assertTrue(self.api("state")["armed"])
        home = self.api("/home/state")
        self.assertEqual((home["produce"], home["machine"], home["line"]["armed"], home["line"]["plc"]), (True, 1, True, True))
        self.assertEqual(home["line"]["stats"]["total"], 24)

    def test_start_button_does_the_same_without_the_production_entry(self):
        self.enable()
        self.until(lambda s: s["gateway"]["running"], "service not opened")
        plc = self.client()
        self.armed()
        self.batch(plc)
        self.assertFalse(self.state["auto"]["launched"])

    def test_instrument_out_of_reach_keeps_the_service_closed_until_it_answers(self):
        self.reachable = False
        self.enable()
        self.until(lambda s: "连不上" in s["auto"]["note"], "no note about the instrument")
        self.assertFalse(self.state["gateway"]["running"])
        self.assertIs(self.state["auto"]["instrument"], False)
        self.reachable = True
        self.until(lambda s: s["gateway"]["running"], "service not opened after the instrument came back")
        self.assertEqual(self.state["auto"]["note"], "")

    def test_reconnect_without_an_open_batch_is_authorised_again(self):
        self.enable()
        self.until(lambda s: s["gateway"]["running"], "service not opened")
        plc = self.client()
        self.armed()
        self.batch(plc)
        plc.close()
        self.until(lambda s: not s["armed"] and not s["gateway"]["plc"], "still authorised after the disconnect")
        again = self.client()
        self.armed()
        self.batch(again)
        self.assertEqual(self.measure.call_count, 2)

    def test_unconfirmed_result_waits_for_a_person_and_is_never_measured_again(self):
        self.enable()
        self.until(lambda s: s["gateway"]["running"], "service not opened")
        plc = self.client()
        self.armed()
        self.interrupt_send(plc)
        plc.close()
        self.until(lambda s: not s["armed"] and not s["gateway"]["plc"], "still authorised after the disconnect")
        again = self.client()
        self.until(lambda s: "尚未结束" in s["auto"]["note"], "no note about the open batch")
        sleep(.3)
        self.assertFalse(self.api("state")["armed"])
        again.sendall(b"1")
        tcp.TcpWorkbench.quiet(self, again)
        self.state = self.api("state")
        self.act("arm", 400, session=self.state["gateway"]["session"])
        self.act("reset", trigger_id=self.state["pending"]["trigger_id"])
        self.armed()
        self.assertEqual(self.measure.call_count, 1)
        self.batch(again)
        self.assertEqual(self.measure.call_count, 2)
        self.assertEqual(self.api("state")["auto"]["hold"], "")

    def test_restart_with_an_unconfirmed_result_opens_the_service_but_does_not_authorise(self):
        self.enable()
        self.until(lambda s: s["gateway"]["running"], "service not opened")
        plc = self.client()
        self.armed()
        self.interrupt_send(plc)
        plc.close()
        self.restart()
        self.until(lambda s: s["gateway"]["running"], "service not opened")
        self.client()
        self.until(lambda s: "尚未结束" in s["auto"]["note"], "no note about the open batch")
        self.assertFalse(self.state["armed"])
        self.assertEqual(self.measure.call_count, 1)

    def test_batch_on_hold_stops_production_until_it_is_reset_on_this_pc(self):
        held = ws.rows()
        held[2].update(status="HOLD", code=None, reason="同批编号重复，请检查串读", requires_review=True)
        self.measure.return_value = (held, "M1-simulated", 2500)
        self.enable()
        self.until(lambda s: s["gateway"]["running"], "service not opened")
        plc = self.client()
        self.armed()
        plc.sendall(b"1")
        self.until(lambda s: not s["armed"] and s["pending"] and s["pending"]["state"] == "DONE", "batch not on hold")
        sleep(.3)
        state = self.api("state")
        self.assertFalse(state["armed"])
        self.assertIn("尚未结束", state["auto"]["note"])
        self.measure.return_value = (ws.rows(), "M1-simulated", 2500)
        self.state = state
        self.act("reset", trigger_id=state["pending"]["trigger_id"])
        self.armed()
        self.assertIsNone(self.state["pending"])

    def test_withdrawing_the_authorisation_or_closing_the_service_pauses_until_started_again(self):
        self.enable()
        self.until(lambda s: s["gateway"]["running"], "service not opened")
        plc = self.client()
        self.armed()
        self.act("disarm")
        self.assertEqual(self.state["auto"]["hold"], m1_line.AUTO_PAUSED)
        sleep(.3)
        self.assertFalse(self.api("state")["armed"])
        plc.sendall(b"1")
        tcp.TcpWorkbench.quiet(self, plc)
        self.state = self.api("state")
        self.act("auto_start")
        self.armed()
        self.batch(plc)
        self.state = self.api("state")
        self.act("auto_stop")
        self.assertFalse(self.state["armed"])
        self.act("close")
        sleep(.3)
        state = self.api("state")
        self.assertFalse(state["gateway"]["running"])
        self.assertEqual(state["auto"]["hold"], m1_line.AUTO_PAUSED)

    def test_storage_fault_stops_production_until_the_workbench_is_restarted(self):
        self.enable()
        self.until(lambda s: s["gateway"]["running"], "service not opened")
        plc = self.client()
        self.armed()
        with patch.object(self.d.line.store, "finish", side_effect=OSError("disk")):
            plc.sendall(b"1")
            self.until(lambda s: s["auto"]["fatal"], "fault not latched")
        self.assertFalse(self.state["armed"])
        sleep(.3)
        self.state = self.api("state")
        self.assertFalse(self.state["armed"])
        self.act("auto_start", 400)

    def test_switching_the_setting_off_ends_it(self):
        self.enable()
        self.until(lambda s: s["gateway"]["running"], "service not opened")
        self.act("close")
        self.state = self.api("state")
        self.act("save", config=dict(self.config, auto_production=False))
        self.act("auto_start", 400)
        sleep(.4)
        state = self.api("state")
        self.assertEqual((state["auto"]["enabled"], state["auto"]["active"], state["gateway"]["running"]), (False, False, False))

    def test_print_jobs_are_sent_only_when_that_setting_is_on(self):
        self.enable(auto_print=True)
        self.until(lambda s: s["gateway"]["running"], "service not opened")
        self.client()
        self.armed()
        self.assertTrue(self.state["print_enabled"])
        self.assertIn("喷码", self.state["message"])

    def test_production_entry_selects_the_combined_test_and_reports_missing_settings(self):
        self.act("save", config=self.config)
        self.d.shutdown()
        self.d.server_close()
        (self.root / desk.LAST).write_bytes(desk.encode({"mode": "identify", "radio_mode": "identify"}))
        self.start(produce=True)
        self.assertEqual(self.d.mode, "combined")
        self.assertEqual(self.d.produce_note, "")
        self.until(lambda s: s["gateway"]["running"], "service not opened")
        self.d.shutdown()
        self.d.server_close()
        cfg = desk.read(self.root, desk.M1)
        cfg["cmp_ip"] = ""
        (self.root / desk.M1).write_bytes(desk.encode(cfg))
        d = desk.Desk(self.root, "test", produce=True)
        self.addCleanup(d.server_close)
        self.assertIn("工程设置", d.produce_note)
        self.assertIsNone(d.line)
        self.assertIn("工程设置", d.home()["note"])
