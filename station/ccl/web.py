import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from .field_results import field_history
from .model import SCENARIOS
from .station import dump


class _LocalHandler(BaseHTTPRequestHandler):
    def log_request(self, code="-", size="-"):
        # A query may contain a scanned code. Only log the method and result.
        self.log_message("%s %s", self.command, code)

    def reply(self, payload, code=200, html=False):
        data = payload if html else dump(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ("text/html" if html else "application/json") + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'; object-src 'none'")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def local(self):
        return self.headers.get_all("Host") == [self.server.address]


class FieldHandler(_LocalHandler):
    """Separate read-only endpoint. Do not inherit simulation methods."""
    panel_url = None

    def do_GET(self):
        if not self.local():
            return self.reply({"error": "仅限本机"}, 403)
        if self.path == "/":
            return self.reply(Path(__file__).with_name("field_console.html").read_bytes(), html=True)
        path, _, query = self.path.partition("?")
        if path != "/records":
            return self.reply({}, 404)
        try:
            args = parse_qs(query, keep_blank_values=True, strict_parsing=True, max_num_fields=2)
            if set(args) - {"machine", "cycle"} or any(len(v) != 1 for v in args.values()):
                raise ValueError
            machine = int(args["machine"][0])
            cycle = int(args["cycle"][0]) if "cycle" in args else None
            if machine not in (1, 2, 3) or cycle is not None and not 1 <= cycle <= 0x7fffffff:
                raise ValueError
            # Keep identifiers out of URLs and browser history.
            raw, = self.headers.get_all("X-CCL-Search", [""])
            code = unquote(raw, errors="strict")
            if len(code) > 256 or not code.isprintable():
                raise ValueError
        except (KeyError, ValueError):
            return self.reply({"error": "请检查机号、批号和编号"}, 400)
        try:
            data = field_history(self.server.results, machine, cycle, code)
        except OSError:
            return self.reply({"error": "无法读取本机记录，请检查结果目录"}, 500)
        self.reply({**data, "panel": self.panel_url == "/field"})

    def do_POST(self):
        self.reply({"error": "仅可查看记录"}, 405)


class FieldConsole(ThreadingHTTPServer):
    # The workbench has a fixed address. On Windows SO_REUSEADDR would let a second program
    # bind a port that is already listening, so the port is taken exclusively there.
    allow_reuse_address = not hasattr(socket, "SO_EXCLUSIVEADDRUSE")
    allow_reuse_port = False

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def __init__(self, results, port=0, handler=FieldHandler):
        super().__init__(("127.0.0.1", port), handler)
        self.results = Path(results).absolute()
        self.address = f"127.0.0.1:{self.server_port}"


class ConsoleHandler(_LocalHandler):

    def do_GET(self):
        if not self.local():
            return self.reply({"error": "仅限本机"}, 403)
        url = urlsplit(self.path)
        if url.path == "/":
            return self.reply(Path(__file__).with_name("console.html").read_bytes(), html=True)
        if url.path != "/records":
            return self.reply({}, 404)
        try:
            args = parse_qs(url.query)
            s = self.server.stations[int(args["machine"][0])]
            code = args.get("code", [""])[0]
            rows = s.history(code)
            number = int(args["cycle"][0]) if "cycle" in args else rows[0]["cycle"] if rows else None
            self.reply({"history": rows, "run": s.report(number) if number else None})
        except (KeyError, ValueError):
            self.reply({"error": "机号或循环号无效"}, 400)

    def do_POST(self):
        if not self.local() or self.headers.get("Origin") != "http://" + self.server.address:
            return self.reply({"error": "仅限本机控制台"}, 403)
        if self.path != "/simulate" or self.headers.get("Content-Type") != "application/json":
            return self.reply({}, 400)
        try:
            n = int(self.headers.get("Content-Length", 0))
            if not 0 < n <= 2048:
                raise ValueError("请求过长")
            data = json.loads(self.rfile.read(n))
            with self.server.mutex:
                s = self.server.stations[data["machine"]]
                case = data["scenario"]
                if case not in SCENARIOS or (s.machine != 1 and case in ("no_ack", "wrong_code")):
                    raise ValueError("当前机台不支持该场景")
                rows = s.history()
                cycle = rows[0]["cycle"] + 1 if rows else 1
                report = s.simulate(cycle, data["mask"], case)
                self.reply({"history": s.history(), "run": report})
        except (ValueError, KeyError, TypeError, RuntimeError) as ex:
            self.reply({"error": str(ex)}, 400)


class Console(ThreadingHTTPServer):
    def __init__(self, stations, port):
        super().__init__(("127.0.0.1", port), ConsoleHandler)
        self.stations = stations
        self.mutex = threading.Lock()
        self.address = f"127.0.0.1:{self.server_port}"
