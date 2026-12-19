import logging
import socketserver
from concurrent.futures import ThreadPoolExecutor
from threading import Lock

from .plc import FrameReader, Kind, encode


class PLCHandler(socketserver.BaseRequestHandler):
    def handle(self):
        reader = FrameReader()
        self.request.settimeout(15)
        try:
            while data := self.request.recv(2048):
                for req in reader.feed(data):
                    reply = self.server.station.receive(req, self.server.scenario)
                    if reply.kind == Kind.BUSY:
                        self.server.schedule(req.cycle)
                    self.request.sendall(encode(reply))
            reader.finish()
        except (ConnectionAbortedError, ConnectionResetError) as ex:
            logging.info("模拟 PLC 主动断连: %s", ex)
        except (OSError, ValueError) as ex:
            logging.warning("PLC 连接已结束: %s", ex)


class SimulationPLC(socketserver.TCPServer):
    """Loopback only. A single client polls a separate station worker."""
    def __init__(self, station, port, scenario="normal"):
        super().__init__(("127.0.0.1", port), PLCHandler)
        self.station = station
        self.scenario = scenario
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.pending = set()
        self.lock = Lock()

    def schedule(self, cycle):
        with self.lock:
            if cycle not in self.pending:
                self.pending.add(cycle)
                self.worker.submit(self._run, cycle)

    def _run(self, cycle):
        try:
            self.station.work(cycle)
        except Exception:
            logging.exception("循环 %d 中断，保留现场待检查", cycle)
        finally:
            with self.lock:
                self.pending.remove(cycle)

    def server_close(self):
        super().server_close()
        self.worker.shutdown(wait=True)
