"""Single-source, bounded UTF-8 line streams for the two scanner ports."""

import json
import re
from select import select
import socket
from threading import Lock, Thread
from time import perf_counter

from .m2_socket import MAX_MESSAGE


ENDING = re.compile(rb"\r\n?|\n")


def reject_stream(client, reply):
    try:
        client.sendall(reply)
        client.shutdown(socket.SHUT_WR)
        # Unread input at close can reset the connection on Windows before ERR is read.
        client.setblocking(False)
        client.recv(MAX_MESSAGE)
    except OSError:
        pass


def _sample(data):
    text = data[:320].decode("utf8", errors="backslashreplace")
    if text.lower().startswith(("authorization:", "cookie:")):
        return "已隐藏连接凭据"
    return json.dumps(text, ensure_ascii=False)[1:-1] + ("…" if len(data) > 320 else "")


class LineGateway:
    def __init__(self, handle, ip):
        self._handle = handle
        self._ip = ip
        self._lock = Lock()
        self._server = self._client = self._processing = None
        self._note = self._sample = ""
        self._buf = bytearray()
        self._started, self._skip_lf = None, False

    def state(self):
        with self._lock:
            role = self.role
            return {"running": self._server is not None, role: self._client is not None,
                    role + "_peer": self._ip if self._client else "", role + "_token": "",
                    role + "_note": self._note, role + "_sample": self._sample}

    def start(self, host, port):
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                server.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            server.bind((host, port))
            server.listen(4)
            server.settimeout(.25)
            self._server = server
            Thread(target=self._run, args=(server,), daemon=True, name="CCL-" + self.role).start()
        except BaseException:
            self.stop()
            server.close()
            raise

    def stop(self):
        with self._lock:
            for sock in (self._client, self._server):
                if sock:
                    sock.close()
            self._server = self._client = self._processing = None

    def _accept(self, server):
        try:
            conn, (ip, _) = server.accept()
        except (ConnectionError, TimeoutError):
            return
        conn.settimeout(1)
        with self._lock:
            if self._server is not server or ip != self._ip or self._client:
                self._note = f"已拒绝{self.label}连接 " + ip + "，请核对地址和连接数"
                conn.close()
                return
            self._client = conn
            if not self._note.startswith("ERR"):
                self._note = self.waiting

    def connected(self, client):
        with self._lock:
            return client is self._client

    def _drop(self, client, exc):
        if self._client is not client:
            return
        if isinstance(exc, OSError):
            self._note = f"{self.label}连接中断，请核对上条记录及原件"
        else:
            message = str(exc) if isinstance(exc, ValueError) else "处理异常"
            self._note = "ERR · " + message[:100] + "，请核对原件"
            reject_stream(client, b"ERR\r\n")
        client.close()
        self._client = self._processing = None

    def _report(self, note, sample=None):
        with self._lock:
            self._note = note
            if sample is not None:
                self._sample = _sample(sample)

    def _read(self, client, received):
        with self._lock:
            if self._client is not client:
                return
            data = client.recv(4096)
            if not data:
                raise ConnectionError
            if self._skip_lf and data.startswith(b"\n"):
                data = data[1:]
            self._skip_lf = data.endswith(b"\r")
            if data and self._processing is client:
                raise ValueError("请等待上次回复后再发送")
        buf = self._buf
        buf.extend(data)
        while buf:
            match = ENDING.search(buf)
            if (match.start() if match else len(buf)) > MAX_MESSAGE:
                self._report("报文过长", buf)
                raise ValueError("单行超过 16 KiB")
            if not match:
                self._started = self._started or received
                self._report("已收到部分数据，等待回车或换行", buf)
                break
            if match.start():
                if not self.multiple and buf[match.end():].strip(b"\r\n"):
                    raise ValueError("请每次只发一条请求")
                self._line(client, bytes(buf[:match.start()]), match.group(), self._started or received)
            del buf[:match.end()]
            self._started = None

    def _run(self, server):
        current = None
        try:
            while True:
                with self._lock:
                    if self._server is not server:
                        return
                    client = self._client
                if current is not client:
                    current = client
                    self._buf.clear()
                    self._started, self._skip_lf = None, False
                try:
                    ready = select([server, client] if client else [server], [], [], .2)[0]
                except (OSError, ValueError):
                    if client and not self.connected(client):
                        continue
                    return
                if client is not None and self.connected(client):
                    try:
                        if self._started is not None and perf_counter() - self._started > 5:
                            raise ValueError("等待行尾超时，请设置回车或换行")
                        if client in ready:
                            self._read(client, perf_counter())
                    except Exception as exc:
                        with self._lock:
                            self._drop(client, exc)
                if server in ready:
                    self._accept(server)
        except (ValueError, OSError):
            pass
        finally:
            self.stop()
