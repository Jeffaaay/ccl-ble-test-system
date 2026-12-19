import json
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict, replace
from pathlib import Path

from . import __version__
from .model import Piece, SCENARIOS, occupied, read_profile
from .plc import Frame, Kind, encode
from .simulator import SimBench
from .workflow import execute, result_for


def dump(obj):
    return json.dumps(obj, allow_nan=False, separators=(",", ":"), ensure_ascii=False)


class Station:
    """One station per file. Record ownership before starting any measurement."""

    def __init__(self, directory: Path, machine: int, cfg=None):
        if machine not in (1, 2, 3):
            raise ValueError("机台编号错误")
        self.machine = machine
        self.cfg = cfg or read_profile()
        self.path = directory / f"sim-m{machine}.sqlite3"
        directory.mkdir(exist_ok=True, parents=True)
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS runs(
                    cycle INTEGER PRIMARY KEY, mask INTEGER NOT NULL,
                    state TEXT NOT NULL, scenario TEXT NOT NULL, profile TEXT NOT NULL,
                    report TEXT, created TEXT NOT NULL DEFAULT (datetime('now','localtime'))
                );
                CREATE TABLE IF NOT EXISTS ids(
                    code TEXT NOT NULL, cycle INTEGER NOT NULL REFERENCES runs,
                    slot INTEGER NOT NULL, PRIMARY KEY(code,cycle,slot)
                );
                CREATE TABLE IF NOT EXISTS transitions(
                    seq INTEGER PRIMARY KEY, cycle INTEGER NOT NULL REFERENCES runs,
                    state TEXT NOT NULL, at_utc TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
                );
                CREATE TABLE IF NOT EXISTS print_orders(
                    cycle INTEGER NOT NULL REFERENCES runs, slot INTEGER NOT NULL,
                    code TEXT NOT NULL UNIQUE, state TEXT NOT NULL, PRIMARY KEY(cycle,slot)
                );
            """)

    @contextmanager
    def db(self, write=False):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            with db:
                db.execute("PRAGMA foreign_keys=ON")
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    @staticmethod
    def transition(db, cycle, state):
        db.execute("UPDATE runs SET state=? WHERE cycle=?", (state, cycle))
        db.execute("INSERT INTO transitions(cycle,state) VALUES(?,?)", (cycle, state))

    def receive(self, f: Frame, scenario="normal") -> Frame:
        err = Frame(Kind.ERROR, f.machine, f.cycle)
        if f.machine != self.machine:
            return err
        if f.kind == Kind.HEARTBEAT:
            return f
        if f.kind not in (Kind.START, Kind.ACK):
            return err
        with self.db(True) as db:
            row = db.execute("SELECT * FROM runs WHERE cycle=?", (f.cycle,)).fetchone()
            if not row:
                if f.kind != Kind.START or scenario not in SCENARIOS:
                    return err
                latest = db.execute("SELECT cycle,state FROM runs ORDER BY cycle DESC LIMIT 1").fetchone()
                if latest and (latest["state"] != "DONE" or f.cycle <= latest["cycle"]):
                    return err
                db.execute("INSERT INTO runs(cycle,mask,state,scenario,profile) VALUES(?,?,?,?,?)",
                           (f.cycle, f.mask, "QUEUED", scenario,
                            dump(self.cfg | {"software": __version__, "plc": "CCL1"})))
                self.transition(db, f.cycle, "QUEUED")
                return replace(f, kind=Kind.BUSY)
            if row["mask"] != f.mask:
                return err
            if row["state"] in ("QUEUED", "RUNNING"):
                return replace(f, kind=Kind.BUSY) if f.kind == Kind.START else err
            res = result_for(f, json.loads(row["report"]))
            if f.kind == Kind.START:
                return res
            if f != replace(res, kind=Kind.ACK):
                return err
            if row["state"] == "RESULT":
                self.transition(db, f.cycle, "DONE")
            return replace(f, kind=Kind.DONE)

    def work(self, cycle: int, factory=SimBench) -> bool:
        with self.db(True) as db:
            row = db.execute("SELECT * FROM runs WHERE cycle=?", (cycle,)).fetchone()
            if not row or row["state"] != "QUEUED":
                return False
            self.transition(db, cycle, "RUNNING")
        req = Frame(Kind.START, self.machine, cycle, row["mask"])
        cfg = json.loads(row["profile"])
        try:
            bench = factory(cycle, cfg, row["scenario"])
            with self.db() as db:
                def seen(code):
                    return db.execute("SELECT 1 FROM ids WHERE code=? LIMIT 1", (code,)).fetchone() is not None
                def record(slot, code, state):
                    self.record_print(cycle, slot, code, state)
                report = execute(req, cfg, bench, seen, record)
            result_for(req, report)
            dump(report)
        except (ValueError, OSError) as ex:
            report = self.hold(req, f"测量未完成，整批隔离 · {ex}")
        self.commit_report(req, report)
        return True

    def record_print(self, cycle, slot, code, state):
        with self.db(True) as db:
            row = db.execute("SELECT state FROM runs WHERE cycle=?", (cycle,)).fetchone()
            if row is None or row["state"] != "RUNNING" or self.machine != 1:
                raise RuntimeError("禁止在当前状态发送喷码数据")
            if state == "PENDING":
                db.execute("INSERT INTO print_orders VALUES(?,?,?,?)", (cycle, slot, code, state))
                db.execute("INSERT INTO ids VALUES(?,?,?)", (code, cycle, slot))
                return
            previous = {"RECEIVED": "PENDING", "REJECTED": "PENDING", "VERIFIED": "RECEIVED"}
            changed = db.execute("""
                UPDATE print_orders SET state=?
                WHERE cycle=? AND slot=? AND code=? AND state=?
            """, (state, cycle, slot, code, previous[state]))
            if changed.rowcount != 1:
                raise RuntimeError("喷码回执与原任务不符")

    @staticmethod
    def hold(req, reason):
        return {"slots": [asdict(Piece(n, reason=reason)) for n in occupied(req)], "events": [reason]}

    def commit_report(self, req, report):
        with self.db(True) as db:
            current = db.execute("SELECT state FROM runs WHERE cycle=?", (req.cycle,)).fetchone()
            if current["state"] != "RUNNING":
                raise RuntimeError("循环状态已经变化")
            for p in report["slots"]:
                for code in set(p["values"].get("cells", [p["code"]])):
                    if code:
                        db.execute("INSERT OR IGNORE INTO ids VALUES(?,?,?)", (code, req.cycle, p["slot"]))
            db.execute("UPDATE runs SET report=? WHERE cycle=?", (dump(report), req.cycle))
            self.transition(db, req.cycle, "RESULT")

    def isolate(self, cycle: int):
        """Operator action for a stopped process. Never resume partially emitted effects."""
        with self.db() as db:
            row = db.execute("SELECT mask FROM runs WHERE cycle=? AND state='RUNNING'", (cycle,)).fetchone()
        if not row:
            raise ValueError("找不到中断的运行批次")
        f = Frame(Kind.START, self.machine, cycle, row["mask"])
        self.commit_report(f, self.hold(f, "中断批次已人工隔离，禁止自动重做"))

    def history(self, code=""):
        with self.db() as db:
            if code:
                rows = db.execute("""SELECT cycle,state,created,scenario FROM runs
                    WHERE cycle IN (SELECT cycle FROM ids WHERE code=?) ORDER BY cycle DESC LIMIT 30""",
                    (code.strip(),))
            else:
                rows = db.execute("SELECT cycle,state,created,scenario FROM runs ORDER BY cycle DESC LIMIT 30")
            return [dict(r) for r in rows]

    def report(self, cycle):
        with self.db() as db:
            row = db.execute("SELECT * FROM runs WHERE cycle=?", (cycle,)).fetchone()
            if row is None:
                raise ValueError("没有该循环记录")
            events = [dict(r) for r in db.execute(
                "SELECT state,at_utc FROM transitions WHERE cycle=? ORDER BY seq", (cycle,))]
            orders = [dict(r) for r in db.execute(
                "SELECT slot,code,state FROM print_orders WHERE cycle=? ORDER BY slot", (cycle,))]
        data = dict(row)
        data["machine"] = self.machine
        data["transitions"] = events
        data["print_orders"] = orders
        data["profile"] = json.loads(data["profile"])
        data.update(json.loads(data.pop("report") or '{"slots":[],"events":[]}'))
        if data["state"] in ("RESULT", "DONE"):
            res = result_for(Frame(Kind.START, self.machine, cycle, data["mask"]), data)
            data["result"] = asdict(res) | {"hex": encode(res).hex(" ")}
        return data

    def simulate(self, cycle: int, mask: int = 255, scenario: str = "normal"):
        req = Frame(Kind.START, self.machine, cycle, mask)
        answer = self.receive(req, scenario)
        if answer.kind == Kind.BUSY:
            self.work(cycle)
            answer = self.receive(req)
        if answer.kind != Kind.RESULT:
            raise ValueError("循环号、槽位或运行状态冲突，请核对上批结果")
        if self.receive(replace(answer, kind=Kind.ACK)).kind != Kind.DONE:
            raise RuntimeError("PLC 确认失败")
        return self.report(cycle)
