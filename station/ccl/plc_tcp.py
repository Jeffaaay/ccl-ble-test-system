"""Single-peer, locally armed PLC transport for the two inspection workbenches."""

from ipaddress import IPv4Address
import select
import socket
from threading import Lock, Thread
from time import perf_counter
from uuid import uuid4


def is_tcp(config):
    return config.get("plc_protocol", "ws") in ("tcp", "tcp_binary")


def result_bytes(reply, binary=False):
    values = reply["results"]
    if len(values) != 8 or any(type(v) is not int or v not in (0, 1) for v in values):
        raise ValueError("本批结果格式不完整")
    return bytes(values) if binary else bytes(48 + v for v in values)


def local_note(state):
    return {"LOCK": "未授权，未执行检测", "BUSY": "工位忙，未启动新批次",
            "HOLD": "待核，禁止放行", "ERR": "请求错误，请核对本批"}.get(state, "未能取得本批结果")


def validate_plc(config, complete=True):
    """complete=False accepts a TCP address that is still empty: settings may be saved one group at a time."""
    if config.get("plc_protocol", "ws") not in ("ws", "tcp", "tcp_binary"):
        raise ValueError("请选择 PLC 传输模式")
    ip = config.get("plc_ip", "")
    if not isinstance(ip, str):
        raise ValueError("请填写 PLC 客户端 IPv4 地址")
    if is_tcp(config) and (ip or complete):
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
    if pending:
        raise ValueError("请先核对上批记录")
    if tcp:
        if not gateway["plc"] or not gateway["session"] or data.get("session") != gateway["session"]:
            raise ValueError("请先连接并核对本次 TCP 客户端，再授权")
        return gateway["session"]
    return ""


class TcpGateway:
    def __init__(self, handle, config, *, deliver):
        self._handle = handle
        self._deliver = deliver
        self._ip = config["plc_ip"]
        self._binary = config["plc_protocol"] == "tcp_binary"
        self._lock = Lock()
        self._server = self._client = None
        self._session = self._note = ""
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
        self._session = ""
        self._processing = False
        self._note = note

    def stop(self):
        with self._lock:
            if self._server:
                self._server.close()
                self._server = None
            self._drop("接口已关闭")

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
        try:
            while True:
                with self._lock:
                    if self._server is not server:
                        return
                    client = self._client
                try:
                    ready = select.select([server, client] if client else [server], [], [], .15)[0]
                except (ValueError, OSError):
                    with self._lock:
                        if self._client is not client:
                            continue
                    return
                if client in ready:
                    try:
                        data = client.recv(4096)
                        if not data:
                            raise ConnectionError
                        if data != (b"\x01" if self._binary else b"1"):
                            raise ValueError
                        self._dispatch(client, perf_counter())
                    except ValueError:
                        with self._lock:
                            if client is self._client:
                                self._drop("收到无效或连续触发，连接已断开，请核对本批")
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

    def _dispatch(self, client, received):
        with self._lock:
            if client is not self._client:
                return
            if self._processing:
                raise ValueError
            self._processing = True
            self._note = "收到检测请求"
            Thread(target=self._reply, args=(client, self._session, received),
                   daemon=True, name="CCL-PLC-request").start()

    def _reply(self, client, session, received):
        def complete(note, payload=None):
            with self._lock:
                if self._client is not client or self._session != session:
                    return False
                if payload is not None:
                    try:
                        client.sendall(payload)
                    except OSError:
                        self._drop("发送中断，请核实本批结果及 PLC 接收状态")
                        return False
                self._processing = False
                self._note = note
                return payload is not None

        try:
            reply = self._handle(self, "plc", {"trigger": 1}, session=session, received=received)
            if reply["state"] != "RESULT":
                complete(local_note(reply["state"]))
                return
            wire = result_bytes(reply, self._binary)

            def send(allowed=True):
                if not allowed:
                    return complete("发送已取消，请核对实物和记录")
                return complete("已回传八位结果，本批结束", wire)

            self._deliver(self, reply, send)
        except ValueError as exc:
            complete(str(exc)[:100])
        except Exception:
            complete("通信处理异常，请核对本批")
