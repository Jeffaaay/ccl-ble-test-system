"""Real WebSocket handshakes on loopback, without any instrument or PLC."""
from concurrent.futures import ThreadPoolExecutor
import json
from socket import create_server
import threading
from time import monotonic, sleep
from unittest import TestCase

from websockets.exceptions import InvalidStatus, ConnectionClosed
from websockets.sync.client import connect

from ccl.m2_socket import Gateway


def ask(client, text):
    client.send(text)
    return json.loads(client.recv(timeout=3))


class SocketTest(TestCase):
    def setUp(self):
        self.calls = []

        def handle(role, data):
            self.calls.append((role, data))
            if role == "plc":
                return dict(state="RESULT", results=[0]*8)
            if data.get("fail") == "input":
                raise ValueError("缺少条码")
            if data.get("fail") == "private":
                raise RuntimeError("secret")
            if data.get("fail") == "number":
                return {"number": float("nan")}
            return dict(ok=True, role=role, data=data)

        self.gateway = Gateway(handle, deliver=lambda gw, result, send: send(True))
        self.addCleanup(self.gateway.stop)

    def open(self, role="scan", *, token=None, path=None, headers=None, **kwargs):
        state = self.gateway.state()
        if token is None:
            token = state[role + "_token"]
        if headers is None:
            headers = {"Authorization": "Bearer " + token}
        url = f"ws://127.0.0.1:{state['port']}" + (path or "/" + role)
        return connect(url, additional_headers=headers, proxy=None, open_timeout=3, close_timeout=1, **kwargs)

    def rejected(self, code, **kwargs):
        with self.assertRaises(InvalidStatus) as raised:
            with self.open(**kwargs):
                self.fail("握手不应成功")
        self.assertEqual(raised.exception.response.status_code, code)

    def test_binding_and_failure_do_not_enable_service(self):
        initial = dict(running=False, host="127.0.0.1", port=0, scan=False, plc=False,
                       scan_token="", plc_token="")
        self.assertEqual(self.gateway.state(), initial)
        for host in ("0.0.0.0", "255.255.255.255", "224.0.0.1", "::", "localhost", "", 0):
            with self.assertRaises(ValueError):
                self.gateway.start(host, 0)
        for port in (-1, 65536, True, "8000", None):
            with self.assertRaises(ValueError):
                self.gateway.start(port=port)
        with create_server(("127.0.0.1", 0)) as used:
            with self.assertRaises(OSError):
                self.gateway.start(*used.getsockname())
        self.assertEqual(self.gateway.state(), initial)
        self.gateway.start()
        state = self.gateway.state()
        self.assertTrue(state["running"])
        self.assertEqual(state["host"], "127.0.0.1")
        self.assertGreater(state["port"], 0)
        self.assertTrue(state["scan_token"] and state["plc_token"])
        self.assertNotEqual(state["scan_token"], state["plc_token"])
        with self.assertRaises(ValueError):
            self.gateway.start()
        self.assertEqual(self.gateway.state(), state)
        self.gateway.stop()
        self.gateway.stop()
        self.assertEqual(self.gateway.state(), initial)

    def test_paths_tokens_and_origin(self):
        self.gateway.start()
        token = self.gateway.state()["scan_token"]
        self.rejected(401, headers={})
        self.rejected(401, token="wrong")
        self.rejected(401, token=token, role="plc")
        self.rejected(401, headers=[("Authorization", "Bearer " + token)] * 2)
        self.rejected(403, origin="http://127.0.0.1")
        self.rejected(403, origin="null")
        self.rejected(404, path="/other")
        self.rejected(404, path="/scan?key=test")
        self.assertEqual(self.calls, [])
        self.assertFalse(self.gateway.state()["scan"])
        self.assertFalse(self.gateway.state()["plc"])

    def test_one_connection_per_role_and_reconnect(self):
        self.gateway.start()
        with self.open() as scan, self.open("plc") as plc:
            self.assertEqual(ask(scan, '{"code":"电芯"}'), dict(ok=True, role="scan", data={"code":"电芯"}))
            plc.send("1")
            self.assertEqual(plc.recv(timeout=2), "00000000")
            self.assertTrue(self.gateway.state()["scan"])
            self.assertTrue(self.gateway.state()["plc"])
            self.rejected(409)
            self.rejected(409, role="plc")
            self.assertTrue(ask(scan, "{}")["ok"])
            plc.send("1")
            self.assertEqual(plc.recv(timeout=2), "00000000")
        deadline = monotonic() + 2
        while (self.gateway.state()["plc"] or self.gateway.state()["scan"]) and monotonic() < deadline:
            sleep(.01)
        self.assertFalse(self.gateway.state()["plc"])
        self.assertFalse(self.gateway.state()["scan"])
        with self.open() as scan:
            self.assertEqual(ask(scan, "{}")["role"], "scan")

    def test_concurrent_handshakes_have_only_one_winner(self):
        self.gateway.start()
        start = threading.Barrier(4)

        def try_connect():
            start.wait(timeout=3)
            try:
                return self.open()
            except InvalidStatus as exc:
                return exc.response.status_code

        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(try_connect) for _ in range(4)]
            attempts = [future.result(timeout=7) for future in futures]
        winners = [self.enterContext(conn) for conn in attempts if not isinstance(conn, int)]
        self.assertEqual(attempts.count(409), 3)
        self.assertEqual(len(winners), 1)
        self.assertTrue(ask(winners[0], "{}")["ok"])

    def test_reuse_port_after_stop(self):
        self.gateway.start()
        port = self.gateway.state()["port"]
        for _ in range(4):
            self.gateway.stop()
            self.gateway.start("127.0.0.1", port)
        with self.open("plc") as plc:
            plc.send("1")
            self.assertEqual(plc.recv(timeout=2), "00000000")

    def test_plc_busy_does_not_queue_a_second_measurement(self):
        entered, release = threading.Event(), threading.Event()
        def blocking(role, data):
            self.calls.append((role, data))
            entered.set()
            release.wait(4)
            return dict(state="RESULT", results=[0]*8)
        self.gateway = Gateway(blocking, deliver=lambda gw, result, send: send(True))
        self.addCleanup(self.gateway.stop)
        self.gateway.start()
        with self.open("plc") as plc:
            try:
                plc.send("1")
                self.assertTrue(entered.wait(2))
                plc.send("1")
                with self.assertRaises(ConnectionClosed):
                    plc.recv(timeout=2)
            finally:
                release.set()
        self.assertEqual(self.calls, [("plc", {"trigger": 1})])

    def test_json_and_handler_errors(self):
        self.gateway.start()
        with self.open() as scan:
            for raw in (b"{}", "{", "[]", "null", '{"a":1,"a":2}', '{"k":{"a":0,"a":1}}',
                        '{"n":NaN}', '{"n":1e999}', '{"s":"\\ud800"}', '{"a":' + "["*1200 + "]"*1200 + "}"):
                self.assertFalse(ask(scan, raw)["ok"])
            self.assertEqual(self.calls, [])
            self.assertEqual(ask(scan, '{"fail":"input"}'), dict(ok=False, error="缺少条码"))
            for issue in ("private", "number"):
                result = ask(scan, json.dumps({"fail": issue}))
                self.assertFalse(result["ok"])
                self.assertNotIn("secret", str(result))
            self.assertTrue(ask(scan, "{}")["ok"])

    def test_message_limit_in_bytes(self):
        self.gateway.start()
        with self.open() as scan:
            with self.assertRaises(ConnectionClosed) as raised:
                ask(scan, '{"code":"' + "测" * 5500 + '"}')
            self.assertEqual(raised.exception.rcvd.code, 1009)
        self.assertFalse(self.calls)

    def test_stop_during_callback_retires_old_session(self):
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()

        def blocking(role, data):
            self.calls.append((role, data))
            if role == "plc":
                return dict(state="RESULT", results=[1]*8)
            if data.get("block"):
                entered.set()
                release.wait(6)
                finished.set()
            return dict(ok=True, role=role)

        self.gateway = Gateway(blocking, deliver=lambda gw, result, send: send(True))
        self.addCleanup(self.gateway.stop)
        self.addCleanup(release.set)
        self.gateway.start()
        issued = self.gateway.state()
        with self.open() as scan, self.open("plc") as plc:
            scan.send('{"block":true}')
            self.assertTrue(entered.wait(2))
            scan.send('{"queued":true}')
            plc.send("1")
            self.assertEqual(plc.recv(timeout=2), "11111111")
            self.gateway.stop()
            self.assertFalse(finished.is_set())
            self.assertFalse(self.gateway.state()["running"])
            with self.assertRaises(ConnectionClosed):
                scan.recv(timeout=2)
            with self.assertRaises(ConnectionClosed):
                plc.recv(timeout=2)
            self.gateway.start()
            self.rejected(401, token=issued["scan_token"])
            self.rejected(401, role="plc", token=issued["plc_token"])
            with self.open() as current:
                release.set()
                self.assertTrue(finished.wait(2))
                self.assertTrue(ask(current, "{}")["ok"])
                self.assertTrue(self.gateway.state()["scan"])
            self.assertEqual(self.calls, [("scan", {"block": True}), ("plc", {"trigger": 1}), ("scan", {})])
