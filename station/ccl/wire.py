"""Per-diagnostic transport capture, isolated from normal acquisition threads."""
from contextvars import ContextVar
from time import perf_counter_ns

capture = ContextVar("capture", default=None)


def _record(device, op, fn, args, kwargs, payload=None):
    events = capture.get()
    if events is None:
        return fn(*args, **kwargs)
    before = perf_counter_ns()
    record = dict(device=device, op=op, start_ns=before)
    try:
        result = fn(*args, **kwargs)
        if op == "recv":
            payload = result
        if device == "JS320":
            record["args"] = [str(v) if not callable(v) else "sample_callback" for v in args]
            record["kwargs"] = kwargs
            if op in ("device_paths", "query"):
                record["return"] = result if isinstance(result, (int, list, str)) else str(result)
        return result
    except Exception as exc:
        record["error"] = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        record["ms"] = (perf_counter_ns() - before) / 1e6
        if payload is not None:
            record["hex"] = payload.hex()
            record["text"] = payload.decode("ascii", "backslashreplace")
        events.append(record)


class Traced:
    def __init__(self, sock, endpoint):
        self.sock, self.endpoint = sock, endpoint

    def __getattr__(self, key):
        return getattr(self.sock, key)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.sock.close()

    def sendall(self, data):
        return _record(self.endpoint, "sendall", self.sock.sendall, (data,), {}, data)

    def recv(self, size):
        return _record(self.endpoint, "recv", self.sock.recv, (size,), {})


def connect(factory, address, *args, **kwargs):
    if capture.get() is None:
        return factory(address, *args, **kwargs)
    endpoint = "%s:%s" % address
    sock = _record(endpoint, "connect", factory, (address, *args), kwargs)
    return Traced(sock, endpoint)


def usb(op, fn, *args, **kwargs):
    return _record("JS320", op, fn, args, kwargs)
