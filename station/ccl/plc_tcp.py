"""Single-peer, locally armed PLC transport for the two inspection workbenches."""

from ipaddress import IPv4Address
import select
import socket
from threading import Lock, Thread
from time import perf_counter
from uuid import uuid4

from .line_tcp import reject_stream
from .m2_socket import MAX_MESSAGE, _decode


# Outcome of one ninth-path re-check as sent to the PLC (optional, off by default).
VERIFY_CODES = {"MATCH": 0, "MISMATCH": 1, "HOLD": 2}


def is_tcp(config):
    return config.get("plc_protocol", "ws") in ("tcp", "tcp_binary")


def verify_notice(record, binary):
    """Three bytes for the PLC: "V", the part's original position 1-8, the code from VERIFY_CODES.

    Text mode sends ASCII (V30), binary mode the letter V and two raw bytes (56 03 00)."""
    slot, code = record["slot"], VERIFY_CODES[record["state"]]
    if type(slot) is not int or not 1 <= slot <= 8:
        raise ValueError("复核位置无效")
    return bytes((0x56, slot, code)) if binary else f"V{slot}{code}".encode("ascii")


def validate_plc(config):
    if config.get("plc_protocol", "ws") not in ("ws", "tcp", "tcp_binary"):
        raise ValueError("请选择 PLC 传输模式")
    ip = config.get("plc_ip", "")
    if not isinstance(ip, str):
        raise ValueError("请填写 PLC 客户端 IPv4 地址")
    if is_tcp(config):
        try:
            addr = IPv4Address(ip)
            if addr.is_multicast or addr.is_unspecified or addr.is_reserved:
                raise ValueError
        except ValueError:
            raise ValueError("请填写允许接入的 PLC 客户端 IPv4 地址") from None


def check_change(old, new, pending):
    def source(config):
        return (config["plc_protocol"], config["plc_ip"]) if is_tcp(config) else ("ws", "")
    if pending and source(old) != source(new):
        raise ValueError("本批未处理，禁止切换 PLC 协议或客户端地址")


def authorization(config, data, gateway, pending):
    if not gateway["running"]:
        raise ValueError("请先开启服务")
    tcp = is_tcp(config)
    if pending and not (tcp and pending["state"] == "DONE" and len(pending["rows"]) == 8
                        and all(r["status"] in ("PASS", "FAIL") for r in pending["rows"])):
        raise ValueError("请先核对上批记录")
    if tcp:
        if not gateway["plc"] or not gateway["session"] or data.get("session") != gateway["session"]:
            raise ValueError("请先连接并核对本次 TCP 客户端，再授权")
        return gateway["session"]
    return ""


def _extract(buf, binary):
    if not binary:
        buf[:] = buf.lstrip(b"\0 \t\r\n")
    if not buf:
        return
    if buf.startswith(b"\x01" if binary else b"1"):
        del buf[:1]
        return {"trigger": 1}
    if buf.startswith(b"A"):
        if not b"ACK".startswith(buf[:3]):
            raise ValueError
        if len(buf) < 11:
            return
        ack = [b - (0 if binary else 48) for b in buf[3:11]]
        if any(x not in (0, 1) for x in ack):
            raise ValueError
        del buf[:11]
        return {"ack": ack}
    if binary or not buf.startswith(b"{"):
        raise ValueError
    quoted = escaped = False
    for i, b in enumerate(buf):
        if escaped:
            escaped = False
        elif quoted and b == 92:
            escaped = True
        elif b == 34:
            quoted = not quoted
        elif not quoted and b == 125:
            if i >= MAX_MESSAGE:
                raise ValueError
            obj = _decode(buf[:i+1].decode("utf8"))
            del buf[:i+1]
            if "ack" in obj:
                if set(obj) != {"trigger_id", "ack"}:
                    raise ValueError
            elif (set(obj) not in ({"trigger"}, {"trigger_id", "trigger"}, {"trigger_id", "trigger", "scan_ids"})
                  or type(obj["trigger"]) is not int or obj["trigger"] != 1):
                raise ValueError
            if "trigger_id" in obj and (not isinstance(obj["trigger_id"], str) or not obj["trigger_id"]):
                raise ValueError
            return obj
    if len(buf) >= MAX_MESSAGE:
        raise ValueError


class TcpGateway:
    def __init__(self, handle, config, *, deliver=None):
        self._handle = handle
        self._deliver = deliver
        self._ip = config["plc_ip"]
        self._binary = config["plc_protocol"] == "tcp_binary"
        self._lock = Lock()
        self._server = self._client = None
        self._session = self._note = self._last = ""
        self._processing = False

    def state(self):
        with self._lock:
            return dict(running=self._server is not None, plc=self._client is not None,
                        peer=self._ip if self._client else "", session=self._session, tcp_note=self._note)

    def start(self, host, port):
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                server.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            server.bind((host, port))
            server.listen(4)
            server.settimeout(.25)
            self._server = server
            Thread(target=self._run, args=(server,), daemon=True, name="CCL-PLC").start()
        except BaseException:
            server.close()
            self._server = None
            raise

    def _drop(self, note):
        if self._client:
            self._client.close()
        self._client = None
        self._session = self._last = ""
        self._processing = False
        self._note = note

    def stop(self):
        with self._lock:
            if self._server:
                self._server.close()
                self._server = None
            self._drop("接口已关闭")

    def notify(self, session, wire, note):
        """Write one message nobody asked for to the authorised PLC connection. True when it went out.

        Replies are written under the same lock, so two messages never mix on the wire."""
        with self._lock:
            if self._client is None or not session or session != self._session:
                return False
            try:
                self._client.sendall(wire)
            except OSError:
                self._drop("发送中断，请核实 PLC 接收状态")
                return False
            self._note = note
            return True

    def _accept(self, server):
        try:
            conn, (ip, _) = server.accept()
        except (ConnectionError, TimeoutError):
            return
        conn.settimeout(1)
        with self._lock:
            if self._server is not server or ip != self._ip or self._client:
                self._note = "拒绝连接 " + ip + ("，已有 PLC 连接" if self._client else "，请核对 PLC 地址")
                conn.close()
                return
            self._session = uuid4().hex
            self._client = conn
            self._note = "已连接，尚未收到启动信号"

    def _run(self, server):
        current = None
        buf = bytearray()
        started = None
        try:
            while True:
                with self._lock:
                    if self._server is not server:
                        return
                    client = self._client
                if client is not current:
                    buf.clear()
                    current, started = client, None
                try:
                    ready = select.select([server, client] if client else [server], [], [], .15)[0]
                except (ValueError, OSError):
                    with self._lock:
                        if self._client is not client:
                            continue
                    return
                if client:
                    try:
                        if started is not None and perf_counter() - started > 4:
                            raise ValueError
                        if client in ready:
                            if started is None:
                                started = perf_counter()
                            data = client.recv(4096)
                            if not data:
                                raise ConnectionError
                            buf.extend(data)
                            request = _extract(buf, self._binary)
                            if request is not None:
                                if not self._binary:
                                    buf[:] = buf.lstrip(b"\0 \t\r\n")
                                if buf:
                                    raise ValueError
                                self._dispatch(client, request, started)
                            if not buf:
                                started = None
                    except (ValueError, RecursionError):
                        with self._lock:
                            if client is self._client:
                                reject_stream(client, b"ERR")
                                self._drop("ERR · 报文格式、长度或等待时间异常，已断开。请核对编码，一发一收")
                    except OSError:
                        with self._lock:
                            if client is self._client:
                                self._drop("PLC 已断开，请核对本批并重新授权")
                if server in ready:
                    self._accept(server)
        except OSError:
            pass
        finally:
            self.stop()

    def _dispatch(self, client, obj, received):
        with self._lock:
            if client is not self._client:
                return
            if self._processing:
                raise ValueError
            self._processing = True
            self._note = "已收到 " + ("确认请求" if "ack" in obj else "检测请求")
            Thread(target=self._reply, args=(client, self._session, obj, self._last, received),
                   daemon=True, name="CCL-PLC-request").start()

    def _reply(self, client, session, obj, last, received):
        result = None
        try:
            if "ack" in obj:
                if not last or obj.get("trigger_id", last) != last:
                    raise ValueError("确认前请先在同一连接接收本批结果")
                obj["trigger_id"] = last
            else:
                # Only a result returned for this request may be acknowledged.
                last = ""
            reply = self._handle(self, "plc", obj, session=session, received=received)
            state = reply["state"]
            if state == "RESULT":
                codes = reply["results"]
                if len(codes) != 8 or any(type(v) is not int or v not in (0, 1) for v in codes):
                    raise ValueError("本批结果格式不完整")
                last = reply["trigger_id"]
                wire = bytes(codes) if self._binary else bytes(48 + v for v in codes)
                note = "已回传八位结果" if self._deliver else "已回传八位结果，等待 ACK"
                result = reply
            elif state in ("LOCK", "HOLD", "ERR", "BUSY", "ACK"):
                wire = state.encode("ascii")
                note = {"LOCK": "LOCK · 收到报文，未授权测量", "HOLD": "HOLD · 待核，禁止放行",
                        "ERR": "ERR · 请核对请求", "BUSY": "BUSY · 工位忙", "ACK": "ACK · 本批已处理"}[state]
            else:
                raise ValueError("未知回复")
        except ValueError as ex:
            wire, note = b"ERR", "ERR · " + str(ex)[:100]
        except Exception:
            wire, note = b"ERR", "ERR · 通信处理异常，请核对本批"
        def send(allowed=True):
            with self._lock:
                if self._client is not client or session != self._session:
                    return False
                try:
                    client.sendall(wire if allowed else b"LOCK")
                except OSError:
                    self._drop("发送中断，请核实本批结果及 PLC 接收状态")
                    return False
                self._processing = False
                self._last = last if allowed else ""
                self._note = note if allowed else "LOCK · 本批发送已取消，请核对实物和记录"
                return allowed

        if result and self._deliver:
            self._deliver(self, result, send)
        else:
            send()
