"""Authenticated WebSocket peers shared by the CCL workbenches."""
from ipaddress import IPv4Address
import json
import math
import secrets
import threading

from websockets.exceptions import ConnectionClosed
from websockets.protocol import State
from websockets.sync.server import serve

from .plc_tcp import result_bytes, local_note


ROLES = ("scan", "plc")
MAX_MESSAGE = 16 * 1024


def _object(pairs):
    obj = dict(pairs)
    if len(pairs) != len(obj):
        raise ValueError("JSON 字段重复")
    return obj


def _validate(value, depth=0):
    if depth > 32:
        raise ValueError("JSON 嵌套过深")
    if isinstance(value, dict):
        for key, item in value.items():
            key.encode("utf-8")
            _validate(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _validate(item, depth + 1)
    elif isinstance(value, str):
        value.encode("utf-8")
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError("JSON 数值无效")


def _decode(raw):
    if not isinstance(raw, str):
        raise ValueError("须使用文本消息")
    obj = json.loads(raw, object_pairs_hook=_object)
    if not isinstance(obj, dict):
        raise ValueError("须发送 JSON 对象")
    _validate(obj)
    return obj


class Gateway:
    def __init__(self, handle, *, roles=ROLES, deliver=None):
        self._roles = roles
        self._deliver = deliver
        self._plc_note = ""
        self._pending = None
        self._handle = handle
        self._lock = threading.Lock()
        self._server = None
        self._tokens = {}
        self._clients = {}

    def state(self):
        with self._lock:
            host, port = self._server.socket.getsockname() if self._server else ("127.0.0.1", 0)
            result = dict(running=self._server is not None, host=host, port=port)
            for role in self._roles:
                client = self._clients.get(role)
                result[role] = client is not None and client.state is State.OPEN
                if role == "plc" and result[role]:
                    result["plc_connection"] = str(client.id)
                if role == "plc" and self._plc_note:
                    result["tcp_note"] = self._plc_note
                result[role + "_token"] = self._tokens.get(role, "")
            return result

    def start(self, host="127.0.0.1", port=0):
        try:
            ip = IPv4Address(host if isinstance(host, str) else "")
        except ValueError:
            raise ValueError("请指定单个本机 IPv4 地址") from None
        if ip.is_unspecified or ip.is_multicast or host == "255.255.255.255":
            raise ValueError("请指定单个本机 IPv4 地址")
        if type(port) is not int or not 0 <= port <= 65535:
            raise ValueError("无效的 WebSocket 端口")
        tokens = {role: secrets.token_urlsafe(32) for role in self._roles}

        def authorize(conn, request, response):
            if response.status_code != 101:
                return
            if "Origin" in request.headers:
                return conn.respond(403, "Origin forbidden")
            role = request.path[1:]
            if role not in tokens or request.path != "/" + role:
                return conn.respond(404, "Unknown endpoint")
            values = request.headers.get_all("Authorization")
            if (len(values) != 1 or not values[0].isascii()
                    or not secrets.compare_digest(values[0], "Bearer " + tokens[role])):
                return conn.respond(401, "Unauthorized")
            with self._lock:
                if tokens is not self._tokens:
                    return conn.respond(503, "Session expired")
                client = self._clients.get(role)
                if client is not None and client.state is not State.CLOSED:
                    return conn.respond(409, "Already connected")
                self._clients[role] = conn

        with self._lock:
            if self._server is not None:
                raise ValueError("WebSocket 服务已开启")
            server = serve(self._receive, host, port, process_response=authorize, compression=None,
                           server_header=None, max_size=MAX_MESSAGE, max_queue=4,
                           open_timeout=3, close_timeout=.5)
            try:
                threading.Thread(target=self._listen, args=(server,), daemon=True, name="CCL-WebSocket").start()
            except RuntimeError:
                server.shutdown()
                raise
            self._server = server
            self._tokens = tokens

    def _listen(self, server):
        try:
            server.serve_forever()
        except OSError:
            with self._lock:
                if self._server is server:
                    raise
        finally:
            self._shutdown(server)

    def stop(self):
        self._shutdown(None)

    def _shutdown(self, owner):
        with self._lock:
            if self._server is None or (owner is not None and self._server is not owner):
                return
            self._server.shutdown()
            self._server = None
            self._tokens = {}
            clients, self._clients = self._clients, {}
        for client in clients.values():
            client.close(1001)

    def _receive(self, conn):
        role = conn.request.path[1:]
        try:
            for raw in conn:
                with self._lock:
                    if self._clients.get(role) is not conn or conn.state is not State.OPEN:
                        return
                if role == "plc":
                    with self._lock:
                        reject = raw != "1" or self._pending is not None
                        if not reject:
                            request = self._pending = object()
                        else:
                            self._plc_note = "收到无效或连续触发，请核对本批"
                    if reject:
                        conn.close(1008)
                        return
                    threading.Thread(target=self._plc, args=(conn, request),
                                     daemon=True, name="CCL-PLC-WS").start()
                    continue
                try:
                    data = _decode(raw)
                except (ValueError, RecursionError):
                    reply = json.dumps(dict(ok=False, error="请发送格式正确、无重复字段的 JSON 文本对象"))
                else:
                    reply = self._reply(role, data)
                with self._lock:
                    if self._clients.get(role) is not conn:
                        return
                conn.send(reply)
        except ConnectionClosed:
            pass
        finally:
            with self._lock:
                if self._clients.get(role) is conn:
                    del self._clients[role]

    def _plc(self, conn, request):
        def send(allowed):
            with self._lock:
                if not allowed or self._clients.get("plc") is not conn or conn.state is not State.OPEN:
                    return False
                conn.send(wire)
                self._pending = None
                self._plc_note = "已回传八位结果，本批结束"
                return True

        note = ""
        try:
            with self._lock:
                if self._clients.get("plc") is not conn or conn.state is not State.OPEN:
                    return
            result = self._handle("plc", {"trigger": 1})
            if result["state"] == "RESULT":
                wire = result_bytes(result).decode("ascii")
                self._deliver(self, result, send)
                return
            note = local_note(result["state"])
        except ValueError as exc:
            note = str(exc)[:100]
        except Exception:
            note = "通信处理异常，请核对本批"
        finally:
            with self._lock:
                if self._pending is request:
                    self._pending = None
                    if note and self._clients.get("plc") is conn:
                        self._plc_note = note

    def _reply(self, role, data):
        try:
            reply = self._handle(role, data)
        except ValueError as exc:
            return json.dumps(dict(ok=False, error=str(exc)))
        except Exception:
            reply = None
        try:
            if isinstance(reply, dict):
                return json.dumps(reply, allow_nan=False)
        except (ValueError, TypeError, RecursionError):
            pass
        return json.dumps(dict(ok=False, error="请求处理失败"))
