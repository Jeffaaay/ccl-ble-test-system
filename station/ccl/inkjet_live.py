"""One M1 inkjet job at a time. A receipt confirms software intake, never physical printing."""

from contextlib import contextmanager
from datetime import datetime
from ipaddress import IPv4Address
from pathlib import Path
import re
import select
import socket
import sqlite3
from time import monotonic
from uuid import uuid4

from .inkjet import BLANK_PACKET, CLEAR_PACKET, REPLY_SIZE, ReplyStream, field_packet


_TIMEOUT = 2.0
# Catch queued bytes, fragmented duplicates and EOF before advancing a slot.
# This protocol has no sequence numbers. A delayed duplicate is indistinguishable
# from a later receipt once the next frame has been sent.
_QUIET = 0.025


def _now():
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def _plan(batch):
    if not isinstance(batch, dict):
        raise ValueError("喷码批次格式错误")
    key, cycle, rows = (batch.get(k) for k in ("trigger_id", "cycle", "rows"))
    if (not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,96}", key)
            or type(cycle) is not int or not 1 <= cycle <= 2147483647):
        raise ValueError("请核对喷码触发号及批号")
    if not isinstance(rows, list) or len(rows) != 8:
        raise ValueError("喷码需要完整八槽结果")
    packets, tags = [], set()
    for slot, row in enumerate(rows, 1):
        if not isinstance(row, dict) or type(row.get("slot")) is not int or row["slot"] != slot:
            raise ValueError("喷码须按槽位 1–8 排列")
        code, status, value = (row.get(k) for k in ("code", "status", "print_value"))
        if type(code) is not int or (status, code) not in (("PASS", 0), ("FAIL", 1)):
            raise ValueError(f"槽 {slot} 结论待核，禁止整批喷码")
        if status == "FAIL":
            if value != "":
                raise ValueError(f"槽 {slot} 不合格，须发送空白占位")
            packets.append(BLANK_PACKET)
        else:
            if (not isinstance(value, str) or not re.fullmatch(r"[0-9A-Fa-f]{12}", value)
                    or value == "000000000000" or row.get("tag_id", value) != value
                    or value.lower() in tags):
                raise ValueError(f"槽 {slot} 喷码 ID 无效、重复或与首测不符")
            tags.add(value.lower())
            packets.append(field_packet(value))
    return key, cycle, packets


def _check(stop):
    if stop.is_set():
        raise ValueError("已中断，请核对实物和喷码队列")


def _quiet(sock, raw, delay):
    if select.select([sock], [], [], delay)[0]:
        extra = sock.recv(512)
        if not extra:
            raise ValueError("喷码连接已断开")
        raw.extend(extra)
        raise ValueError("收到额外喷码数据，无法确认回执对应位置")


def _exchange(sock, packet, stop, raw, first):
    _check(stop)
    _quiet(sock, raw, _QUIET if first else 0)
    _check(stop)
    sock.settimeout(_TIMEOUT)
    sock.sendall(packet)
    deadline = monotonic() + _TIMEOUT
    stream = ReplyStream()
    while True:
        _check(stop)
        left = deadline - monotonic()
        if left <= 0:
            raise TimeoutError
        sock.settimeout(min(left, .1))
        try:
            data = sock.recv(512)
        except TimeoutError:
            # Poll the stop event without extending the receipt deadline.
            continue
        if not data:
            raise ValueError("喷码连接中断，未收齐回执")
        raw.extend(data)
        if len(raw) > REPLY_SIZE:
            raise ValueError("喷码回执多于一帧或有额外数据")
        try:
            replies = stream.feed(data)
        except ValueError as exc:
            raise ValueError("喷码回执格式或校验异常") from exc
        if replies:
            if not replies[0]:
                raise ValueError("喷码软件拒收")
            break
    _quiet(sock, raw, _QUIET)
    _check(stop)


class Printer:
    """No network activity until an explicit send_batch or clear call."""

    def __init__(self, root):
        self.path = Path(root) / "inkjet.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db(write=True, initialize=True) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS jobs (
                    key TEXT PRIMARY KEY NOT NULL, cycle INTEGER UNIQUE,
                    host TEXT NOT NULL, port INTEGER NOT NULL, started TEXT NOT NULL, updated TEXT NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('SENDING','RECEIVED','HOLD','RESOLVED')),
                    accepted INTEGER NOT NULL, total INTEGER NOT NULL, message TEXT NOT NULL
                )""")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS outstanding ON jobs((1))
                          WHERE state IN ('SENDING','HOLD')""")
            db.execute("""
                CREATE TABLE IF NOT EXISTS frames (
                    key TEXT NOT NULL REFERENCES jobs(key), position INTEGER NOT NULL,
                    packet BLOB NOT NULL, reply BLOB, updated TEXT,
                    PRIMARY KEY(key, position)
                )""")
            db.execute("""UPDATE jobs SET state='HOLD',updated=?,message=?
                          WHERE state='SENDING'""",
                       (_now(), "上次喷码操作中断，收件状态不明，请核对实物和喷码队列，禁止重发"))

    @contextmanager
    def _db(self, write=False, initialize=False):
        try:
            db = sqlite3.connect(self.path, timeout=5)
            try:
                db.row_factory = sqlite3.Row
                with db:
                    db.execute("PRAGMA foreign_keys=ON")
                    db.execute("PRAGMA synchronous=FULL")
                    if initialize:
                        db.execute("PRAGMA journal_mode=WAL")
                    db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                    yield db
            finally:
                db.close()
        except sqlite3.Error as exc:
            raise OSError("喷码日志操作失败，请检查磁盘和文件占用，停止发送并核对队列") from exc

    def state(self):
        with self._db() as db:
            row = db.execute("SELECT * FROM jobs ORDER BY rowid DESC LIMIT 1").fetchone()
            return dict(blocked=bool(row and row["state"] in ("SENDING", "HOLD")),
                        last=dict(row) if row else None)

    def resolve(self, key):
        """Acknowledge a manual reconciliation, never erase the original job or resend it."""
        if not isinstance(key, str) or not key:
            raise ValueError("请核对喷码任务号")
        with self._db(write=True) as db:
            changed = db.execute("""UPDATE jobs SET state='RESOLVED',updated=?,
                                    message=message || '。已人工核对，未重发'
                                    WHERE key=? AND state='HOLD'""", (_now(), key))
            if changed.rowcount != 1:
                raise ValueError("请核对当前待处理的喷码任务")

    def send_batch(self, batch, host, port, stop):
        self._submit(*_plan(batch), host, port, stop)

    def clear(self, host, port, stop):
        # The internal prefix is outside the permitted trigger ID alphabet.
        self._submit("@clear." + uuid4().hex, None, [CLEAR_PACKET], host, port, stop)

    def _reserve(self, key, cycle, packets, host, port):
        try:
            addr = IPv4Address(host if isinstance(host, str) else "")
            if addr.is_multicast or addr.is_reserved or addr.is_unspecified:
                raise ValueError
        except ValueError:
            raise ValueError("请填写喷码软件的 IPv4 地址") from None
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("喷码端口应为 1–65535")
        with self._db(write=True) as db:
            if db.execute("SELECT 1 FROM jobs WHERE state IN ('SENDING','HOLD')").fetchone():
                raise ValueError("上次喷码操作尚未核对，禁止继续")
            if db.execute("SELECT 1 FROM jobs WHERE key=? OR cycle=?", (key, cycle)).fetchone():
                raise ValueError("喷码触发号或批号已使用，禁止重发")
            now = _now()
            db.execute("""INSERT INTO jobs VALUES(?,?,?,?,?,?,'SENDING',0,?,?)""",
                       (key, cycle, host, port, now, now, len(packets), "等待喷码软件收件回执"))
            db.executemany("INSERT INTO frames(key,position,packet) VALUES(?,?,?)",
                           [(key, i, packet) for i, packet in enumerate(packets, 1)])

    def _submit(self, key, cycle, packets, host, port, stop):
        # Commit the entire plan before connecting. No exception releases this ID.
        self._reserve(key, cycle, packets, host, port)
        position, raw = 0, bytearray()
        try:
            _check(stop)
            with socket.create_connection((host, port), timeout=_TIMEOUT) as sock:
                for position, packet in enumerate(packets, 1):
                    raw = bytearray()
                    # Keep the writer lock across one exchange. A second process
                    # cannot resolve a job between the status check and sendall.
                    with self._db(write=True) as db:
                        active = db.execute("""SELECT 1 FROM jobs
                            WHERE key=? AND state='SENDING' AND accepted=?""",
                                            (key, position - 1)).fetchone()
                        if not active:
                            raise ValueError("喷码任务已中断")
                        _exchange(sock, packet, stop, raw, position == 1)
                        now = _now()
                        db.execute("UPDATE frames SET reply=?,updated=? WHERE key=? AND position=?",
                                   (raw, now, key, position))
                        db.execute("UPDATE jobs SET accepted=?,updated=? WHERE key=?", (position, now, key))
            _check(stop)
            with self._db(write=True) as db:
                message = "喷码软件已确认收件，实际喷印待核" if cycle else "喷码软件已收到清队命令，请核实队列"
                done = db.execute("""UPDATE jobs SET state='RECEIVED',updated=?,message=?
                    WHERE key=? AND state='SENDING' AND accepted=total""", (_now(), message, key))
                if done.rowcount != 1:
                    raise ValueError("喷码收件状态未确认")
        except Exception as exc:
            if isinstance(exc, TimeoutError):
                reason = "喷码通信超时"
            elif isinstance(exc, ConnectionError):
                reason = "喷码连接失败或中断"
            elif isinstance(exc, (ValueError, OSError)):
                reason = str(exc) or "喷码通信或日志操作失败"
            else:
                reason = "喷码操作异常"
            stage = f"第 {position} 帧" if position else "连接前或连接时"
            message = f"{stage}发生异常，{reason}。请核对实物和喷码队列，禁止重发"
            with self._db(write=True) as db:
                changed = db.execute("""UPDATE jobs SET state='HOLD',updated=?,message=?
                    WHERE key=? AND state='SENDING'""", (_now(), message, key))
                if changed.rowcount and position:
                    db.execute("""UPDATE frames SET reply=?,updated=?
                        WHERE key=? AND position=? AND reply IS NULL""", (raw, _now(), key, position))
            raise ValueError(message) from exc
