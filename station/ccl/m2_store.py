"""M2 scan queue and immutable batch assignments. CSV files are recoverable views."""

from collections import Counter
from contextlib import contextmanager
import csv
from datetime import date, datetime
import io
import math
import os
from pathlib import Path
import sqlite3
from uuid import uuid4


_LIMITS = ("v_min", "v_max", "r_min", "r_max")
_RESULTS = ("volts", "mohm", "status", "code", "reason")
_PAGE_SIZE = 50
_PRODUCTS = """
    SELECT p.id, scan_id, scanned_at, qr1, qr2, p.trigger_id, cycle, slot,
           measured_at, volts, mohm, status, code, reason, v_min, v_max, r_min, r_max,
           r.trigger_id IS NOT NULL AS retest
      FROM products p LEFT JOIN batches b ON p.trigger_id=b.trigger_id
      LEFT JOIN retest_batches r ON p.trigger_id=r.trigger_id
"""
_DAILY = _PRODUCTS + """
     WHERE p.day=?1
     UNION ALL
    SELECT id, scan_id, scanned_at, qr1, qr2, NULL, NULL, NULL, NULL, NULL, NULL,
           'CLEARED', NULL, '清空待测队列 · ' || cleared_at, NULL, NULL, NULL, NULL, 0
      FROM cleared_scans WHERE day=?1
"""
_HEADER = ("产品序号", "扫码事件ID", "扫码时间", "二维码1", "二维码2", "触发ID", "批号", "槽位",
           "检测时间", "电压(V)", "内阻(mΩ)", "状态", "结果码", "原因",
           "电压下限(V)", "电压上限(V)", "内阻下限(mΩ)", "内阻上限(mΩ)")


def _now():
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def _day(value):
    try:
        if date.fromisoformat(value).isoformat() == value:
            return value
    except (TypeError, ValueError):
        pass
    raise ValueError("日期格式应为 YYYY-MM-DD")


def _text(value):
    if not isinstance(value, str) or not value.strip() or not value.isprintable() or len(value) > 256:
        raise ValueError("请核对扫码内容和事件编号")
    return value


def _number(value):
    return type(value) in (float, int) and math.isfinite(value)


def _product(row):
    item = dict(row)
    if item.pop("retest"):
        item["retest"] = True
    item["limits"] = {key: item.pop(key) for key in _LIMITS}
    return item


def _batch(db, row):
    if row is None:
        return None
    items = db.execute(_PRODUCTS + " WHERE p.trigger_id=? ORDER BY slot", (row["trigger_id"],))
    batch = dict(trigger_id=row["trigger_id"], cycle=row["cycle"], state=row["state"],
                 limits={key: row[key] for key in _LIMITS}, rows=[_product(item) for item in items])
    if any(item.get("retest") for item in batch["rows"]):
        batch["retest"] = True
    source = db.execute("SELECT plc_protocol, plc_ip FROM plc_sources WHERE trigger_id=?",
                        (row["trigger_id"],)).fetchone()
    if source:
        batch["config"] = dict(source)
    return batch


def _with_marks(db, rows):
    """Keep pre-upgrade confirmations bound to their original scan events."""
    if not rows:
        return rows
    keys = [row["scan_id"] for row in rows]
    marks = dict(db.execute("SELECT scan_id, confirmed_at FROM battery_marks WHERE scan_id IN ("
                            + ",".join("?" for _ in keys) + ")", keys))
    for row in rows:
        row["battery_missing"] = row["scan_id"] in marks
        if row["battery_missing"]:
            row["missing_confirmed_at"] = marks[row["scan_id"]]
    return rows


def _lookup(db, trigger_id):
    return _batch(db, db.execute("SELECT * FROM batches WHERE trigger_id=?", (_text(trigger_id),)).fetchone())


def _results(rows):
    by_slot = {}
    if not isinstance(rows, list) or len(rows) != 8:
        raise ValueError("请提交原批次八个槽位的结果")
    for item in rows:
        if not isinstance(item, dict) or not set(_RESULTS).issubset(item):
            raise ValueError("电检结果字段不完整")
        slot = item.get("slot")
        if type(slot) is not int or not 1 <= slot <= 8 or slot in by_slot:
            raise ValueError("电检结果槽位有误或重复")
        volts, mohm, status, code, reason = (item[key] for key in _RESULTS)
        if (status not in ("HOLD", "PASS", "FAIL") or code is not None and type(code) is not int
                or code != {"PASS": 0, "FAIL": 1, "HOLD": None}[status]
                or not isinstance(reason, str)
                or any(not _number(v) for v in (volts, mohm) if v is not None or status == "PASS")):
            raise ValueError("电检状态、结果码或读数不符")
        by_slot[slot] = (volts, mohm, status, code, reason)
    return by_slot


def _safe(value):
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")):
        return "'" + value
    return value


def _write_csv(db, day, stream):
    writer = csv.writer(stream)
    writer.writerow(_HEADER)
    for row in db.execute(_DAILY + " ORDER BY 1", (day,)):
        values = dict(row)
        if values.pop("retest"):
            values["reason"] = "调试复测 · " + (values["reason"] or values["status"])
        writer.writerow(map(_safe, values.values()))


def _stats(db, day):
    row = db.execute("SELECT passed,failed,hold,waiting,busy FROM days WHERE day=?", (_day(day),)).fetchone()
    counts = dict(row) if row else dict(passed=0, failed=0, hold=0, waiting=0, busy=0)
    # The original daily counters include every scan. Keep their trigger intact on upgrades.
    retests = db.execute("SELECT passed,failed,hold,busy FROM retest_days WHERE day=?", (day,)).fetchone()
    if retests:
        for key in retests.keys():
            counts[key] -= retests[key]
    stats = dict(total=sum(counts.values()), **counts)
    if retests:
        stats["retested"] = sum(retests)
    cleared = db.execute("SELECT COUNT(*) FROM cleared_scans WHERE day=?", (day,)).fetchone()[0]
    if cleared:
        stats["cleared"] = cleared
    return stats


def _queue_snapshot(db):
    # FIFO only removes the head. New scans always receive a higher id, even after clearing.
    count, last = db.execute("""
        SELECT COALESCE(SUM(waiting),0),
               COALESCE((SELECT MAX(id) FROM products WHERE status='WAIT'),0) FROM days
    """).fetchone()
    return count, f"{count}:{last}"


class Store:
    def __init__(self, root: Path, *, deferred=False):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "inspection.sqlite3"
        self.warning = ""
        self.deferred = deferred
        with self._db(initialize=True) as db:
            db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS batches (
                    trigger_id TEXT PRIMARY KEY NOT NULL, cycle INTEGER UNIQUE NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('BUSY','DONE','ACK')),
                    v_min REAL NOT NULL, v_max REAL NOT NULL, r_min REAL NOT NULL, r_max REAL NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS one_active ON batches((1)) WHERE state!='ACK';
                CREATE TABLE IF NOT EXISTS plc_sources (
                    trigger_id TEXT PRIMARY KEY NOT NULL REFERENCES batches,
                    plc_protocol TEXT NOT NULL, plc_ip TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS retest_batches (
                    trigger_id TEXT PRIMARY KEY NOT NULL REFERENCES batches
                );
                CREATE TABLE IF NOT EXISTS products (
                    id INTEGER PRIMARY KEY, scan_id TEXT NOT NULL UNIQUE, day TEXT NOT NULL,
                    scanned_at TEXT NOT NULL, qr1 TEXT NOT NULL, qr2 TEXT NOT NULL,
                    trigger_id TEXT REFERENCES batches, slot INTEGER CHECK(slot BETWEEN 1 AND 8),
                    measured_at TEXT, volts REAL, mohm REAL,
                    status TEXT NOT NULL DEFAULT 'WAIT' CHECK(status IN ('WAIT','BUSY','HOLD','PASS','FAIL')),
                    code INTEGER, reason TEXT NOT NULL DEFAULT '', UNIQUE(trigger_id,slot)
                );
                CREATE INDEX IF NOT EXISTS by_day ON products(day);
                CREATE INDEX IF NOT EXISTS fifo ON products(id) WHERE status='WAIT';
                CREATE INDEX IF NOT EXISTS first_qr ON products(qr1);
                CREATE INDEX IF NOT EXISTS second_qr ON products(qr2);
                CREATE TABLE IF NOT EXISTS cleared_scans (
                    id INTEGER PRIMARY KEY, scan_id TEXT NOT NULL UNIQUE, day TEXT NOT NULL,
                    scanned_at TEXT NOT NULL, qr1 TEXT NOT NULL, qr2 TEXT NOT NULL, cleared_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS by_cleared_day ON cleared_scans(day);
                CREATE TABLE IF NOT EXISTS battery_marks (
                    scan_id TEXT PRIMARY KEY NOT NULL REFERENCES products(scan_id) ON DELETE CASCADE,
                    confirmed_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS days (
                    day TEXT PRIMARY KEY, revision INTEGER NOT NULL DEFAULT 1,
                    published INTEGER NOT NULL DEFAULT 0, waiting INTEGER NOT NULL DEFAULT 1,
                    busy INTEGER NOT NULL DEFAULT 0, passed INTEGER NOT NULL DEFAULT 0,
                    failed INTEGER NOT NULL DEFAULT 0, hold INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS retest_days (
                    day TEXT PRIMARY KEY NOT NULL REFERENCES days,
                    busy INTEGER NOT NULL, passed INTEGER NOT NULL,
                    failed INTEGER NOT NULL, hold INTEGER NOT NULL
                );
                CREATE TRIGGER IF NOT EXISTS inspected_retest AFTER UPDATE OF status ON products
                WHEN EXISTS(SELECT 1 FROM retest_batches WHERE trigger_id=NEW.trigger_id) BEGIN
                    INSERT INTO retest_days(day,busy,passed,failed,hold)
                    VALUES(NEW.day,NEW.status='BUSY',NEW.status='PASS',NEW.status='FAIL',NEW.status='HOLD')
                    ON CONFLICT(day) DO UPDATE SET
                        busy=busy+excluded.busy-(OLD.status='BUSY'), passed=passed+excluded.passed,
                        failed=failed+excluded.failed, hold=hold+excluded.hold;
                END;
                CREATE TRIGGER IF NOT EXISTS scanned AFTER INSERT ON products BEGIN
                    INSERT INTO days(day) VALUES(NEW.day) ON CONFLICT(day) DO UPDATE
                    SET revision=revision+1, waiting=waiting+1;
                END;
                CREATE TRIGGER IF NOT EXISTS inspected AFTER UPDATE OF status ON products BEGIN
                    UPDATE days SET revision=revision+1,
                        waiting=waiting-(OLD.status='WAIT'), busy=busy+(NEW.status='BUSY')-(OLD.status='BUSY'),
                        passed=passed+(NEW.status='PASS'), failed=failed+(NEW.status='FAIL'),
                        hold=hold+(NEW.status='HOLD')
                    WHERE day=NEW.day;
                END;
            """)
        self._sync()

    @contextmanager
    def _db(self, write=False, initialize=False):
        try:
            db = sqlite3.connect(self.path, timeout=10)
            db.row_factory = sqlite3.Row
            try:
                with db:
                    db.execute("PRAGMA foreign_keys=ON")
                    db.execute("PRAGMA synchronous=FULL")
                    if initialize:
                        db.execute("PRAGMA journal_mode=WAL")
                    else:
                        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                    yield db
            finally:
                db.close()
        except sqlite3.Error as exc:
            raise OSError("二号机记录库操作失败，请检查磁盘和文件占用") from exc

    def _sync(self):
        if not self.deferred:
            self.flush()

    def _publish(self, day):
        directory = self.root / _day(day)
        pending = directory / f".{uuid4().hex}.tmp"
        try:
            with self._db() as db:
                marker = db.execute("SELECT revision FROM days WHERE day=? AND revision>published",
                                    (day,)).fetchone()
                if not marker:
                    return
                version = marker[0]
                directory.mkdir(exist_ok=True)
                with pending.open("x", encoding="utf-8-sig", newline="") as f:
                    _write_csv(db, day, f)
                    f.flush()
                    os.fsync(f.fileno())
            with self._db(write=True) as db:
                if db.execute("UPDATE days SET published=? WHERE day=? AND published<?",
                              (version, day, version)).rowcount:
                    pending.replace(directory / "Inspection_Report.csv")
        finally:
            pending.unlink(missing_ok=True)

    def flush(self):
        """Publish complete snapshots. Scans during export stay pending for the next pass."""
        try:
            with self._db() as db:
                pending = db.execute("SELECT day FROM days WHERE revision>published ORDER BY day").fetchall()
            blocked = []
            for day, in pending:
                try:
                    self._publish(day)
                except OSError:
                    blocked.append(day)
            self.warning = ("主库已保存，CSV 暂未更新，请关闭占用文件并重试：" + "、".join(blocked)
                            if blocked else "")
        except (OSError, ValueError, csv.Error):
            self.warning = "主库已保存，CSV 暂未更新，请检查文件占用和磁盘空间"

    def scan(self, scan_id, qr1, qr2):
        values = tuple(map(_text, (scan_id, qr1, qr2)))
        with self._db(write=True) as db:
            if db.execute("SELECT 1 FROM cleared_scans WHERE scan_id=?", (scan_id,)).fetchone():
                raise ValueError("该扫码事件已清队，请使用新的事件编号")
            row = db.execute(_PRODUCTS + " WHERE scan_id=?", (scan_id,)).fetchone()
            if row is None:
                now = _now()
                db.execute("""
                    INSERT INTO products(id,scan_id,qr1,qr2,scanned_at,day)
                    VALUES(MAX(COALESCE((SELECT MAX(id) FROM products),0),
                               COALESCE((SELECT MAX(id) FROM cleared_scans),0))+1,?,?,?,?,?)
                """, (*values, now, now[:10]))
                row = db.execute(_PRODUCTS + " WHERE scan_id=?", (scan_id,)).fetchone()
            elif (row["qr1"], row["qr2"]) != (qr1, qr2):
                raise ValueError("扫码事件编号已使用，二维码内容不一致")
        self._sync()
        return _product(row)

    def pending(self, limit=8):
        if type(limit) is not int or limit < 0:
            raise ValueError("待测数量无效")
        with self._db() as db:
            rows = [_product(row) for row in db.execute(
                _PRODUCTS + " WHERE status='WAIT' ORDER BY p.id LIMIT ?", (limit,))]
            return _with_marks(db, rows)

    def waiting(self):
        with self._db() as db:
            return db.execute("SELECT COALESCE(SUM(waiting),0) FROM days").fetchone()[0]

    def queue_snapshot(self):
        with self._db() as db:
            return _queue_snapshot(db)

    def clear_queue(self, expected):
        """Archive the confirmed FIFO in one transaction. Never move an assigned product."""
        with self._db(write=True) as db:
            if db.execute("SELECT 1 FROM batches WHERE state!='ACK'").fetchone():
                raise ValueError("请先核对并复位上一批")
            count, version = _queue_snapshot(db)
            if not count or version != expected:
                raise ValueError("队列为空或已变化，请刷新后核对")
            archived = db.execute("""
                INSERT INTO cleared_scans(id,scan_id,day,scanned_at,qr1,qr2,cleared_at)
                SELECT id,scan_id,day,scanned_at,qr1,qr2,? FROM products
                 WHERE status='WAIT' AND trigger_id IS NULL
            """, (_now(),)).rowcount
            if archived != count:
                raise ValueError("队列数量不符，未清空")
            removed = db.execute("DELETE FROM products WHERE status='WAIT' AND trigger_id IS NULL")
            if removed.rowcount != count:
                raise ValueError("待测记录与存档不符，未清空")
            db.execute("UPDATE days SET revision=revision+1,waiting=0 WHERE waiting>0")
        self._sync()
        return count

    def reserve(self, trigger_id, cycle, limits, order, *, plc_protocol="ws", plc_ip="", retest_ids=None):
        _text(trigger_id)
        if type(cycle) is not int or not 1 <= cycle <= 0x7fffffff:
            raise ValueError("批号无效")
        if (not isinstance(order, list) or any(type(i) is not int for i in order)
                or sorted(order) != list(range(1, 9))):
            raise ValueError("槽位顺序须为不重复的 1–8")
        if (not isinstance(limits, dict) or not all(_number(limits.get(k)) for k in _LIMITS)
                or limits["v_min"] > limits["v_max"] or limits["r_min"] > limits["r_max"]):
            raise ValueError("请核对本批上下限")
        with self._db(write=True) as db:
            if db.execute("SELECT 1 FROM batches WHERE trigger_id=? OR cycle=?", (trigger_id, cycle)).fetchone():
                raise ValueError("触发编号或批号已使用")
            if db.execute("SELECT 1 FROM batches WHERE state!='ACK'").fetchone():
                raise ValueError("上一批尚未复位")
            queue = db.execute("SELECT id,scan_id FROM products WHERE status='WAIT' ORDER BY id LIMIT 8").fetchall()
            if len(queue) != 8:
                raise ValueError("待测产品不足 8 件")
            if retest_ids is not None and retest_ids != [row["scan_id"] for row in queue]:
                raise ValueError("复测队首八件已变化，请重新核对扫码顺序和实物")
            db.execute("INSERT INTO batches VALUES(?,?,'BUSY',?,?,?,?)",
                       (trigger_id, cycle, *(limits[k] for k in _LIMITS)))
            if retest_ids is not None:
                db.execute("INSERT INTO retest_batches(trigger_id) VALUES(?)", (trigger_id,))
            if plc_protocol != "ws":
                db.execute("INSERT INTO plc_sources VALUES(?,?,?)", (trigger_id, plc_protocol, plc_ip))
            db.executemany("UPDATE products SET trigger_id=?,slot=?,status='BUSY' WHERE id=?",
                           [(trigger_id, slot, row["id"]) for slot, row in zip(order, queue)])
            rows = _with_marks(db, _lookup(db, trigger_id)["rows"])
        self._sync()
        return rows

    def duplicated(self, trigger_id):
        with self._db() as db:
            batch = _lookup(db, trigger_id)
            if not batch:
                raise ValueError("未找到锁定批次")
            rows = batch["rows"]
            first = min(row["id"] for row in rows)
            counts = Counter(row[key] for row in rows for key in ("qr1", "qr2") if row[key] != "NA")
            repeated = {qr for qr, n in counts.items() if n > 1}
            if not batch.get("retest"):
                previous = """
                    SELECT 1 FROM products p WHERE p.id<? AND (p.qr1=? OR p.qr2=?)
                      AND NOT EXISTS(SELECT 1 FROM retest_batches r WHERE r.trigger_id=p.trigger_id) LIMIT 1
                """
                repeated.update(qr for qr in counts if db.execute(previous, (first, qr, qr)).fetchone())
            return {row["slot"] for row in rows if row["qr1"] in repeated or row["qr2"] in repeated}

    def finish(self, trigger_id, results):
        by_slot = _results(results)
        with self._db(write=True) as db:
            batch = _lookup(db, trigger_id)
            if not batch:
                raise ValueError("未找到锁定批次")
            if batch["state"] == "BUSY":
                now = _now()
                db.executemany("""
                    UPDATE products SET volts=?,mohm=?,status=?,code=?,reason=?,measured_at=?
                     WHERE trigger_id=? AND slot=?""",
                    [(*values, now, trigger_id, slot) for slot, values in by_slot.items()])
                db.execute("UPDATE batches SET state='DONE' WHERE trigger_id=?", (trigger_id,))
                batch = _lookup(db, trigger_id)
            elif any(tuple(row[k] for k in _RESULTS) != by_slot[row["slot"]] for row in batch["rows"]):
                raise ValueError("本批已完成，禁止更改检测结果")
        self._sync()
        return batch

    def batch(self, trigger_id):
        with self._db() as db:
            return _lookup(db, trigger_id)

    def active(self):
        with self._db() as db:
            return _batch(db, db.execute("SELECT * FROM batches WHERE state!='ACK'").fetchone())

    def latest(self):
        with self._db() as db:
            return _batch(db, db.execute("SELECT * FROM batches ORDER BY rowid DESC LIMIT 1").fetchone())

    def ack(self, trigger_id):
        with self._db(write=True) as db:
            batch = _lookup(db, trigger_id)
            if not batch or batch["state"] == "BUSY":
                raise ValueError("仅可复位已完成的批次")
            db.execute("UPDATE batches SET state='ACK' WHERE trigger_id=?", (trigger_id,))
            batch["state"] = "ACK"
        self._sync()
        return batch

    def stats(self, day):
        with self._db() as db:
            return _stats(db, day)

    def history(self, day, page=1):
        if type(page) is not int or page < 1:
            raise ValueError("页号无效")
        with self._db() as db:
            stats = _stats(db, day)
            size = stats["total"] + stats.get("cleared", 0) + stats.get("retested", 0)
            pages = max(1, (size + _PAGE_SIZE - 1) // _PAGE_SIZE)
            page = min(page, pages)
            items = db.execute(_DAILY + " ORDER BY 1 DESC LIMIT ? OFFSET ?",
                               (day, _PAGE_SIZE, (page - 1) * _PAGE_SIZE))
            return dict(rows=[_product(item) for item in items], page=page, pages=pages, **stats)

    def csv(self, day):
        _day(day)
        self._sync()
        with self._db() as db, io.StringIO(newline="") as f:
            _write_csv(db, day, f)
            return f.getvalue().encode("utf-8-sig")
