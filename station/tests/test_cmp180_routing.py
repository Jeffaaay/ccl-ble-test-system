"""Two independently latched BLE measurement instances on one offline SCPI session."""

from itertools import product
import json
import re
import unittest
from unittest.mock import patch

from ccl import cmp180_live as rf
from test_cmp180_live import FakeSocket, GOOD, MISS, MOD, OTHER, TAG, payload


ALL_ON = dict(release=True, split=True, rx_only=True)
GEN = "SOUR:GPRF:GEN:STAT?"
CAT2 = "CAT:BLU:MEAS2:SPAT1?"
ROUTE2 = 'ROUT:BLU:MEAS2:SPAT "RF2.1"'
STATE1 = "FETCh:BLUetooth:MEAS1:MEValuation:STATe:ALL?"
STATE2 = "FETCh:BLUetooth:MEAS2:MEValuation:STATe:ALL?"
DATA2 = "FETCh:BLUetooth:MEASurement2:MEValuation:DPAYload:CURRent?"
STOP1 = "ABORt:BLUetooth:MEAS1:MEValuation"
STOP2 = "ABORt:BLUetooth:MEAS2:MEValuation"


class DualSocket(FakeSocket):
    def __init__(self):
        super().__init__()
        self.units = {1: FakeSocket(), 2: FakeSocket()}
        self.replies[GEN] = b"OFF\n"
        for index, unit in self.units.items():
            unit.state = "OFF,ADJ,INV"
            unit.repetition = "CONT"
            paths = ",".join(f'"RF{index}.{port}"' for port in range(1, 9))
            self.replies[f"CAT:BLU:MEAS{index}:SPAT1?"] = (paths + "\n").encode()

    def sendall(self, data):
        command = data.decode("ascii").rstrip("\n")
        if command in self.replies and isinstance(self.replies[command], Exception):
            self.commands.append(command)
            raise self.replies[command]
        match = re.search(r":MEAS(?:urement)?([12]?):", command)
        if not match or command in self.replies:
            return super().sendall(data)
        self.commands.append(command)
        unit = self.units[int(match[1] or 1)]
        local = command[:match.start(1)] + command[match.end(1):]
        if local.endswith(":REPetition?"):
            self.pending.extend((unit.repetition + "\n").encode())
        elif ":REPetition " in local:
            unit.repetition = local.split()[-1]
        elif local.endswith(":STATe:ALL?"):
            self.pending.extend((unit.state + "\n").encode())
        elif local.startswith("ABORt:"):
            unit.state = "OFF,ADJ,INV"
            unit.current = ("6,NAV,NAV,NAV,NAV,NAV", "6,NAV", "6,0")
        else:
            if local.startswith("INIT:"):
                unit.state = "RDY,ADJ,ACT"
                if not unit.captures:
                    tag = TAG if "RF1." in unit.route else OTHER
                    unit.captures.append((GOOD, MOD, payload(tag)))
            unit.sendall((local + "\n").encode())
            self.pending.extend(unit.pending)
            unit.pending.clear()


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.dial = self.enterContext(patch.object(rf.socket, "create_connection"))
        self.enterContext(patch.object(rf.select, "select", side_effect=lambda seq, *_:
                                       ([s for s in seq if s.pending], [], [])))

    def instrument(self):
        self.dial.return_value = sock = DualSocket()
        return sock

    def test_eight_combinations_keep_switches_independent(self):
        for split, release, rx_only in product((False, True), repeat=3):
            flags = dict(split=split, release=release, rx_only=rx_only)
            sock = self.instrument()
            with self.subTest(**flags):
                with rf.CMP180("fake", routing=flags) as radio:
                    for port in ("RF1.5", "RF2.1", "RF2.2"):
                        radio.prepare(port)
                        result = radio.measure(port)
                        self.assertEqual(result["readback"]["port"], port)
                        self.assertEqual(result["tag_id"], TAG if port == "RF1.5" else OTHER)
                        if any(flags.values()):
                            self.assertEqual(result["instance"], int(port[2]) if split else 1)
                cmds = sock.commands
                self.assertTrue(sock.closed)
                self.assertEqual(cmds.count("*CLS;*RST"), 1)
                self.assertEqual(sum(c.startswith("INIT:") for c in cmds), 9)
                self.assertEqual(sum(c.startswith("ABORt:") for c in cmds), 2 if release else 0)
                self.assertEqual(sum(":STATe:ALL?" in c for c in cmds), 11 if release else 0)
                self.assertEqual(any(":REPetition" in c for c in cmds), release)
                self.assertEqual(cmds.count(GEN), int(rx_only))
                self.assertEqual(sum(":GPRF:GEN:SPATh" in c for c in cmds), 0 if rx_only else 6)
                self.assertEqual(cmds.count(CAT2), int(split))
                self.assertEqual(ROUTE2 in cmds, split)
                self.assertEqual(cmds.count(DATA2), 6 if split else 0)

    def test_invalid_flags_cannot_open_session(self):
        for options in ({"new": False}, {"split": "false"}, {"release": 1}, {"rx_only": None}, []):
            with self.subTest(options=options), self.assertRaises(ValueError):
                rf.CMP180("fake", routing=options)
        self.dial.assert_not_called()

    def test_group_boundaries_and_exit_release_in_order(self):
        sock = self.instrument()
        with rf.CMP180("fake", routing=ALL_ON) as radio:
            radio.measure("RF1.5")
            radio.prepare("RF2.1")
            result = radio.measure("RF2.1")
            self.assertNotIn(STOP2, sock.commands)
        cmds = sock.commands
        self.assertLess(cmds.index(CAT2), cmds.index(ROUTE2))
        start = cmds.index(STOP1)
        self.assertEqual(cmds[start:start + 3], [STOP1, "*OPC?", STATE1])
        self.assertLess(start + 2, cmds.index(ROUTE2))
        self.assertGreater(cmds.index(STOP2), max(i for i, cmd in enumerate(cmds) if cmd == DATA2))
        self.assertIn(STATE2, cmds[cmds.index(STOP2):])
        self.assertEqual(result["tag_id"], OTHER)
        self.assertEqual([c["raw"]["dpayload"] for c in result["channels"]], [payload(OTHER)] * 3)
        second = cmds[cmds.index(ROUTE2):]
        for c in second:
            if ":BLU" in c:
                self.assertRegex(c, r":MEAS(?:urement)?2:")
        self.assertIn("CONFigure:BLUetooth:MEAS2:MEValuation:REPetition SING", second)
        self.assertIn("CONFigure:BLUetooth:MEAS2:MEValuation:REPetition?", second)

    def test_back_to_first_group_does_not_inherit_second_group(self):
        sock = self.instrument()
        with rf.CMP180("fake", routing=ALL_ON) as radio:
            results = [radio.measure(p) for p in ("RF1.2", "RF2.1", "RF1.2")]
        self.assertEqual([r["tag_id"] for r in results], [TAG, OTHER, TAG])
        self.assertEqual([c for c in sock.commands if c.startswith("ABORt:")], [STOP1, STOP2])
        self.assertEqual(sock.commands.count('ROUT:BLU:MEAS1:SPAT "RF1.2"'), 2)

    def test_unsupported_or_misrouted_second_group_never_triggers_or_falls_back(self):
        for query, reply in ((CAT2, b'"RF2.2","RF2.3"\n'), (CAT2, b'"RF2.10"\n'), (CAT2, TimeoutError()),
                             ("ROUT:BLU:MEAS2:SPAT?", b'"RF1.1"\n'),
                             ("CONFigure:BLUetooth:MEAS2:MEValuation:REPetition?", b"CONT\n"),
                             (GEN, b"ON\n"), (GEN, b"PEND\n")):
            sock = self.instrument()
            sock.replies[query] = reply
            with self.subTest(query=query, reply=reply):
                with self.assertRaises(rf.CMP180Error) as err, rf.CMP180("fake", routing=ALL_ON) as radio:
                    radio.measure("RF2.1")
                self.assertEqual(err.exception.partial["status"], "HOLD")
                self.assertTrue(sock.closed)
                self.assertFalse(any(c.startswith("INIT:") for c in sock.commands))
                if query in (CAT2, GEN):
                    self.assertNotIn(ROUTE2, sock.commands)

    def test_incomplete_catalog_blocks_entire_planned_rf2_group(self):
        sock = self.instrument()
        sock.replies[CAT2] = b'"RF2.1"\n'
        planned = ["RF1.4", "RF2.1", "RF2.2"]
        with self.assertRaises(rf.CMP180Error) as err, rf.CMP180("fake", routing=ALL_ON, planned_ports=planned) as radio:
            radio.measure("RF1.4")
            radio.measure("RF2.1")
        self.assertEqual(err.exception.partial["requested_port"], "RF2.2")
        self.assertIn(STOP1, sock.commands)
        self.assertNotIn(ROUTE2, sock.commands)
        self.assertEqual(sum(x.startswith("INIT:") for x in sock.commands), 3)

    def test_release_must_complete_before_changing_route(self):
        sock = self.instrument()
        with self.assertRaises(rf.CMP180Error) as err, rf.CMP180("fake", routing=ALL_ON) as radio:
            radio.measure("RF1.4")
            sock.replies[STATE1] = b"OFF,ADJ,ACT\n"
            radio.measure("RF2.1")
        self.assertEqual(err.exception.partial["status"], "HOLD")
        self.assertNotIn(ROUTE2, sock.commands)
        self.assertTrue(sock.closed)

    def test_unconfirmed_capture_blocks_all_reads(self):
        for reply in (b"RDY,ADJ,NAV\n", b"OFF,ADJ,INV\n", b"RDY\n", TimeoutError()):
            sock = self.instrument()
            sock.replies[STATE2] = reply
            with self.subTest(reply=reply), self.assertRaises(rf.CMP180Error):
                with rf.CMP180("fake", routing=ALL_ON) as radio:
                    radio.measure("RF2.1")
            self.assertFalse(any(":PVTime:" in c or ":DPAYload:" in c for c in sock.commands))
            self.assertTrue(sock.closed)

    def test_field_single_shot_reaches_ready_after_deallocation(self):
        # Actual sequence through STATe:ALL? from the field. Only the following
        # PVTime, modulation and payload replies are simulated for the capture.
        sock = self.instrument()
        query = rf._FETCH + "STATe:ALL?"
        states = iter([b"RUN,ADJ,ACT\n", b"RUN,ADJ,ACT\n", b"RDY,ADJ,INV\n"])
        sock.replies[query] = next(states)

        def poll(_):
            self.assertFalse(any(":PVTime:" in c for c in sock.commands))
            sock.replies[query] = next(states)

        with patch.object(rf, "sleep", poll), rf.CMP180("fake", routing={"release": True}) as radio:
            result = radio.measure("RF1.1")
        self.assertEqual(result["tag_id"], TAG)
        self.assertEqual([c["measurement_state"] for c in result["channels"]], ["RDY,ADJ,INV"] * 3)
        self.assertEqual(sock.commands.count(query), 5)
        self.assertEqual(sock.commands.count(rf._INIT), 3)
        self.assertEqual(sum(":DPAYload:" in c for c in sock.commands), 3)

    def test_ready_without_resources_still_requires_valid_data(self):
        sock = self.instrument()
        sock.replies[STATE1] = b"RDY,ADJ,INV\n"
        sock.units[1].captures = [MISS, ("99,NAV,NAV,NAV,NAV,NAV",), (GOOD, MOD, "0,0")]
        with rf.CMP180("fake", routing=ALL_ON, max_attempts=1) as radio:
            result = radio.measure("RF1.1")
        self.assertEqual((result["tag_id"], result["status"]), ("", "HOLD"))
        self.assertEqual([c["reliability"] for c in result["channels"][:2]], [6, 99])
        self.assertEqual(sum(":DPAYload:" in c for c in sock.commands), 1)

    def test_standalone_release_only_aborts_meas1(self):
        sock = self.instrument()
        sock.units[1].state = sock.units[2].state = "RDY,ADJ,ACT"
        result = rf.release_measurement("fake", 5026)
        self.assertEqual(self.dial.call_args.args[0], ("fake", 5026))
        self.assertEqual(sock.commands, ["*IDN?", STOP1, "*OPC?", STATE1, "SYSTem:ERRor?"])
        self.assertEqual([e["command"] for e in result["trace"]], sock.commands)
        self.assertEqual((result["instance"], result["identity"]), (1, sock.identity))
        self.assertEqual((result["state"], result["confirmed"]), ("OFF,ADJ,INV", True))
        self.assertEqual(sock.units[2].state, "RDY,ADJ,ACT")
        self.assertTrue(sock.closed)
        json.dumps(result, allow_nan=False)

    def test_standalone_release_needs_identity_and_strict_off_confirmation(self):
        for query, reply in (("*IDN?", b"Example,NOTCMP180,DEMO,1\n"),
                             (STOP1, TimeoutError("write failed")), ("*OPC?", b"0\n"),
                             (STATE1, b"RDY,ADJ,INV\n"), (STATE1, b"OFF,ADJ,ACT\n"),
                             (STATE1, TimeoutError()), ("SYSTem:ERRor?", b'-113,"Undefined header"\n')):
            sock = self.instrument()
            sock.replies[query] = reply
            with self.subTest(query=query, reply=reply):
                with self.assertRaises(rf.CMP180Error) as err:
                    rf.release_measurement("fake")
                record = err.exception.partial
                self.assertFalse(record["confirmed"])
                self.assertEqual(record["status"], "HOLD")
                self.assertEqual(record["trace"][-1]["command"], query)
                self.assertEqual(sock.commands[-1], query)
                self.assertEqual(sock.commands.count(STOP1), int(query != "*IDN?"))
                self.assertTrue(sock.closed)
                json.dumps(record, allow_nan=False)

    def test_manual_release_connection_errors_preserve_evidence(self):
        self.dial.side_effect = ConnectionRefusedError("offline")
        with self.assertRaises(rf.CMP180Error) as err:
            rf.release_measurement("fake")
        self.assertEqual(err.exception.partial["trace"], [])
        self.assertFalse(err.exception.partial["confirmed"])
        self.dial.side_effect = None
        sock = self.instrument()
        with patch.object(sock, "close", side_effect=OSError("close failed")), self.assertRaises(rf.CMP180Error) as err:
            rf.release_measurement("fake")
        self.assertFalse(err.exception.partial["confirmed"])
        self.assertEqual(err.exception.partial["state"], "OFF,ADJ,INV")
        self.assertEqual(sock.commands.count(STOP1), 1)

    def test_manual_release_total_deadline_includes_polling(self):
        sock = self.instrument()
        sock.replies[STATE1] = b"OFF,PEND,ACT\n"
        now = 0.

        def advance(seconds):
            nonlocal now
            now += seconds

        with (patch.object(rf, "monotonic", lambda: now), patch.object(rf, "sleep", advance),
              self.assertRaises(rf.CMP180Error) as err):
            rf.release_measurement("fake", timeout_s=.075)
        self.assertFalse(err.exception.partial["confirmed"])
        self.assertEqual(err.exception.partial["elapsed_ms"], 75)
        self.assertEqual(sock.commands.count(STOP1), 1)
        self.assertEqual(sock.commands.count(STATE1), 4)
        self.assertTrue(sock.closed)

    def test_pending_state_and_queued_resources_delay_reads_without_retrigger(self):
        sock = self.instrument()
        replies = iter([b"RDY,PEND,ACT\n", b"RUN,ADJ,QUE\n", b"RDY,ADJ,ACT\n"])
        sock.replies[STATE2] = next(replies)

        def progress(_):
            self.assertFalse(any(":PVTime:" in c for c in sock.commands))
            sock.replies[STATE2] = next(replies)

        with patch.object(rf, "sleep", progress), rf.CMP180("fake", routing=ALL_ON) as radio:
            result = radio.measure("RF2.1")
            del sock.replies[STATE2]
        self.assertEqual(result["tag_id"], OTHER)
        self.assertEqual(sum(c.startswith("INIT:") for c in sock.commands), 3)
        self.assertEqual(sock.commands.count(DATA2), 3)

    def test_stuck_release_respects_remaining_measurement_budget(self):
        now = 0.
        sock = self.instrument()

        def advance(seconds):
            nonlocal now
            now += seconds
            self.assertLessEqual(now, .075)

        with (patch.object(rf, "monotonic", lambda: now), patch.object(rf, "sleep", advance),
              self.assertRaises(rf.CMP180Error) as err, rf.CMP180("fake", routing=ALL_ON) as radio):
            radio.measure("RF1.4")
            sock.replies[STATE1] = b"OFF,PEND,ACT\n"
            radio.measure("RF2.1", budget_s=.075)
        self.assertTrue(sock.closed)
        self.assertNotIn(ROUTE2, sock.commands)
        self.assertEqual(err.exception.partial["status"], "HOLD")
        self.assertFalse(radio.routing_log[-1]["confirmed"])

    def test_failed_final_release_is_visible_even_after_valid_data(self):
        sock = self.instrument()
        with self.assertRaises(rf.CMP180Error) as err, rf.CMP180("fake", routing=ALL_ON) as radio:
            result = radio.measure("RF2.4")
            sock.replies[STATE2] = TimeoutError()
        self.assertEqual(result["tag_id"], OTHER)
        self.assertEqual(err.exception.partial["status"], "HOLD")
        self.assertTrue(sock.closed)
        self.assertEqual(sock.commands.count(STOP2), 1)

    def test_controlled_stop_after_rf2_releases_once_without_another_capture(self):
        sock = self.instrument()
        with self.assertRaises(InterruptedError), rf.CMP180("fake", routing=ALL_ON) as radio:
            radio.prepare("RF2.1")
            radio.measure("RF2.1")
            raise InterruptedError("已停止，不再测下一槽")
        self.assertEqual(sock.commands.count(STOP2), 1)
        self.assertTrue(radio.routing_log[-1]["confirmed"])
        self.assertEqual(sum(cmd.startswith("INIT:") for cmd in sock.commands), 3)
        self.assertTrue(sock.closed)

    def test_failed_measurement_closes_stream_without_further_commands(self):
        sock = self.instrument()
        sock.replies[DATA2] = TimeoutError()
        with self.assertRaises(rf.CMP180Error), rf.CMP180("fake", routing=ALL_ON) as radio:
            radio.measure("RF2.1")
        self.assertEqual(sock.commands[-1], DATA2)
        self.assertTrue(sock.closed)

    def test_split_only_capture_error_names_port_stage_and_instance(self):
        sock = self.instrument()
        sock.replies[DATA2] = TimeoutError()
        with self.assertRaises(rf.CMP180Error) as failure, rf.CMP180("fake", routing={"split": True}) as radio:
            radio.prepare("RF2.1")
            radio.measure("RF2.1")
        error = failure.exception.partial
        self.assertEqual((error.get("route_stage"), error["instance"], error["port"]), ("capture", 2, "RF2.1"))
        self.assertEqual(sock.commands[-1], DATA2)

    def test_6_and_99_never_inherit_first_instance_payload(self):
        sock = self.instrument()
        sock.units[2].captures = [MISS, ("99,NAV,NAV,NAV,NAV,NAV",),
                                  ("99" + GOOD[1:], MOD, payload(OTHER))]
        with rf.CMP180("fake", routing=ALL_ON) as radio:
            radio.measure("RF1.2")
            result = radio.measure("RF2.1")
        self.assertEqual([c["reliability"] for c in result["channels"]], [6, 99, 99])
        self.assertEqual((result["tag_id"], result["status"]), ("", "HOLD"))
        self.assertEqual(sock.commands.count(DATA2), 1)
        self.assertEqual(result["channels"][2]["temperature_diagnostic"]["tag_id"], OTHER)
