import socket
import threading
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path

from ccl.plc import Frame, Kind, FRAME_SIZE, encode, decode
from ccl.station import Station
from ccl.transport import SimulationPLC


def read(sock):
    buf = b""
    while len(buf) < FRAME_SIZE:
        packet = sock.recv(FRAME_SIZE - len(buf))
        if not packet:
            raise EOFError
        buf += packet
    return decode(buf)


class LoopbackTest(unittest.TestCase):
    def test_reconnect_and_poll(self):
        with tempfile.TemporaryDirectory() as tmp:
            station = Station(Path(tmp), 2)
            with SimulationPLC(station, 0, "mixed") as srv:
                t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
                t.start()
                start = Frame(Kind.START, 2, 42, 0xef)
                packet = encode(start)
                hb = Frame(Kind.HEARTBEAT, 2, 42)
                try:
                    with socket.create_connection(srv.server_address, 2) as sock:
                        sock.sendall(packet[:5])
                        sock.sendall(packet[5:] + encode(hb))
                        self.assertEqual(read(sock), replace(start, kind=Kind.BUSY))
                        self.assertEqual(read(sock), hb)
                    with socket.create_connection(srv.server_address, 2) as sock:
                        for _ in range(100):
                            sock.sendall(packet)
                            out = read(sock)
                            if out.kind != Kind.BUSY:
                                break
                            time.sleep(.01)
                        self.assertEqual(out, Frame(Kind.RESULT, 2, 42, 0xef, 12, 64, 12))
                        ack = replace(out, kind=Kind.ACK)
                        sock.sendall(encode(ack))
                    with socket.create_connection(srv.server_address, 2) as sock:
                        sock.sendall(encode(ack) + packet)
                        self.assertEqual(read(sock), replace(ack, kind=Kind.DONE))
                        self.assertEqual(read(sock), out)
                        sock.sendall(encode(replace(start, mask=255)))
                        self.assertEqual(read(sock).kind, Kind.ERROR)
                    self.assertEqual([s["state"] for s in station.report(42)["transitions"]],
                                     ["QUEUED", "RUNNING", "RESULT", "DONE"])
                finally:
                    srv.shutdown()
                    t.join(2)
