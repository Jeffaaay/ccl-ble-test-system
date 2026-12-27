"""Durable first-station batches, per-slot identity checks and daily CSV views."""

from collections import Counter
from contextlib import contextmanager
import csv
from datetime import date, datetime
import io
import json
import math
import os
from pathlib import Path
import re
import sqlite3
from uuid import uuid4


PORTS = ["RF1.1", "RF1.2", "RF1.3", "RF1.4", "RF1.5", "RF2.1", "RF2.2", "RF2.3"]
_CHANNELS = ("37", "38", "39")
_CODES = {"PASS": 0, "FAIL": 1, "HOLD": None}
_PAGE_SIZE = 48
_HEADER = (
    "检测时间", "触发ID", "批号", "槽位", "射频口", "JS320通道", "标签ID", "电压(V)", "表观电阻(Ω)",
    "频道37(dBm)", "频道38(dBm)", "频道39(dBm)", "峰值37(dBm)", "峰值38(dBm)", "峰值39(dBm)",
    "参与计算脉冲组", "各次判定电压(V)", "状态", "结果码", "原因", "喷码内容(非回执)",
    "电压取值", "电压下限(V)", "电压上限(V)", "功率下限(dBm)", "功率上限(dBm)", "参考电流(mA)",
    "表观电阻上限(Ω)", "射频限值", "手动批次", "路径衰减(dB)", "批耗时(ms)", "原始记录",
    "复核请求ID", "复核时间", "二维码", "原标签ID", "复读ID", "复核状态", "复核原因", "复核记录",
    # Added in v0.4.22 at the end, so the columns before keep their positions.
    "频率准确度37(kHz)", "频率准确度38(kHz)", "频率准确度39(kHz)", "频率漂移37(kHz)", "频率漂移38(kHz)",
    "频率漂移39(kHz)", "频偏37(kHz)", "频偏38(kHz)", "频偏39(kHz)",
)
_FREQUENCY = ("accuracy", "drift", "offset")
_HISTORY = """
    SELECT b.started,b.trigger_id,b.cycle,b.config,b.folder,b.elapsed_ms,s.data,
           v.data AS verification,v.updated AS checked_at
      FROM batches b JOIN slots s ON s.cycle=b.cycle
      LEFT JOIN checks v ON v.rowid=(
          SELECT rowid FROM checks WHERE cycle=s.cycle AND slot=s.slot ORDER BY rowid DESC LIMIT 1)
     WHERE b.day=? AND b.state!='BUSY'
"""


def _now():
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def _day(value):
    try:
        if date.fromisoformat(value).isoformat() == value:
            return value
    except (TypeError, ValueError):
        pass
    raise ValueError("日期格式应为 YYYY-MM-DD")


def _key(value):
    if not isinstance(value, str) or not value.strip() or not value.isprintable() or len(value) > 256:
        raise ValueError("请核对事件编号")
    return value


def _cycle(value):
    if type(value) is not int or not 1 <= value <= 0x7fffffff:
        raise ValueError("批号无效")
    return value


def _json(value):
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise ValueError("一号机记录含无效数据") from exc


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _busy(config):
    order = config.get("order") if isinstance(config, dict) else None
    if (not isinstance(order, list) or any(type(i) is not int for i in order)
            or sorted(order) != list(range(1, 9))):
        raise ValueError("请核对八个射频口各自对应的 JS320 通道")
    return [dict(slot=i, port=port, channel=order[i-1], tag_id="", volts=None, ohms=None,
                 power_dbm={}, status="BUSY", code=None, reason="", print_value=None)
            for i, port in enumerate(PORTS, 1)]


def all_unmeasured(rows):
    return len(rows) == 8 and all(r.get("acquisition_ng") is True for r in rows)


def _results(rows, config):
    if not isinstance(rows, list) or len(rows) != 8:
        raise ValueError("请提交完整八槽结果")
    by_slot = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("槽位结果格式错误")
        slot = row.get("slot")
        if type(slot) is not int or not 1 <= slot <= 8 or slot in by_slot:
            raise ValueError("结果槽位有误或重复")
        if (row.get("port") != PORTS[slot-1] or type(row.get("channel")) is not int
                or row["channel"] != config["order"][slot-1]):
            raise ValueError("结果与原批射频口或 JS320 通道不符")
        status, code, tag = row.get("status"), row.get("code"), row.get("tag_id")
        if (status not in ("PASS", "FAIL", "HOLD") or "code" not in row or code != _CODES[status]
                or code is not None and type(code) is not int or not isinstance(row.get("reason"), str)):
            raise ValueError("一号机状态、结果码或原因不符")
        acquisition_ng = row.get("acquisition_ng", False)
        if type(acquisition_ng) is not bool:
            raise ValueError("采集异常标志无效")
        if acquisition_ng:
            failed = status == "FAIL" and "measured_status" not in row
            print_hold = status == "HOLD" and config.get("print_enabled") and row.get("measured_status") == "FAIL"
            if (config.get("manual") is not False or row.get("requires_review")
                    or not row["reason"] or not (failed or print_hold)):
                raise ValueError("采集异常只能在 PLC 批次中判为不合格")
        missing = acquisition_ng and tag in ("", "000000000000")
        if status != "HOLD" and not missing and (not isinstance(tag, str) or not re.fullmatch("[a-fA-F0-9]{12}", tag)
                                                 or tag == "000000000000"):
            raise ValueError("缺少有效标签 ID，不能判定")
        power = row.get("power_dbm")
        if (not isinstance(power, dict) or power.keys() - set(_CHANNELS)
                or not {"volts", "ohms", "tag_id"}.issubset(row)):
            raise ValueError("槽位结果字段不完整")
        values = [row["volts"], row["ohms"], *(power.get(k) for k in _CHANNELS)]
        if any(not _number(x) for x in values if x is not None or status == "PASS"):
            raise ValueError("电压、表观电阻或三频道功率读数无效")
        by_slot[slot] = dict(row, print_value={"PASS": tag, "FAIL": "", "HOLD": None}[status])
    if all_unmeasured(rows):
        for row in by_slot.values():
            row["print_value"] = None
    return [by_slot[i] for i in range(1, 9)]


def _batch(db, condition, params=()):
    row = db.execute("SELECT * FROM batches " + condition, params).fetchone()
    if not row:
        return None
    slots = db.execute("SELECT data FROM slots WHERE cycle=? ORDER BY slot", (row["cycle"],))
    return dict(trigger_id=row["trigger_id"], cycle=row["cycle"], started=row["started"],
                state=row["state"], config=json.loads(row["config"]), folder=row["folder"],
                elapsed_ms=row["elapsed_ms"], rows=[json.loads(s[0]) for s in slots])


def _lookup(db, trigger_id):
    return _batch(db, "WHERE trigger_id=?", (_key(trigger_id),))


def _stats(db, day):
    row = db.execute("SELECT passed,failed,hold FROM days WHERE day=?", (_day(day),)).fetchone()
    counts = dict(row) if row else dict(passed=0, failed=0, hold=0)
    return dict(total=sum(counts.values()), **counts)


def _history(row):
    v = json.loads(row["verification"]) if row["verification"] else {}
    return dict(json.loads(row["data"]), started=row["started"], cycle=row["cycle"],
                trigger_id=row["trigger_id"], verify_state=v.get("state", ""), qr=v.get("qr", ""),
                reread=v.get("tag_id", ""), verify_reason=v.get("reason", ""),
                request_id=v.get("request_id", ""), checked_at=row["checked_at"],
                expected=v.get("expected", ""), verify_folder=v.get("folder", ""))


def _frequency(slot, channel):
    """One channel's frequency readings. Records older than v0.4.22 have none."""
    values = slot.get("freq_khz")
    values = values.get(channel) if isinstance(values, dict) else None
    return values if isinstance(values, dict) else {}


def _safe(value):
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")):
        return "'" + value
    return value


def _write_csv(db, day, stream):
    writer = csv.writer(stream)
    writer.writerow(_HEADER)
    last = None
    for row in db.execute(_HISTORY + " ORDER BY b.rowid,s.slot", (day,)):
        if row["cycle"] != last:
            last = row["cycle"]
            cfg = json.loads(row["config"])
            settings = [cfg.get(k) for k in ("voltage_mode", "v_min", "v_max", "dbm_min", "dbm_max",
                                             "reference_ma", "resistance_max_ohm")]
            settings.extend([_json(cfg.get("limits")), cfg.get("manual")])
            attenuation = cfg.get("attenuation_db") or {}
        s = _history(row)
        writer.writerow(map(_safe, (
            s["started"], s["trigger_id"], s["cycle"], s["slot"], s["port"], s["channel"],
            s["tag_id"], s["volts"], s["ohms"], *(s["power_dbm"].get(k) for k in _CHANNELS),
            *(s.get("peak_power_dbm", {}).get(k) for k in _CHANNELS), s.get("pulse_sets"),
            _json(s.get("voltages", [])), s["status"], s["code"], s["reason"], s["print_value"],
            *settings, attenuation.get(str(s["channel"])), row["elapsed_ms"],
            row["folder"], s["request_id"], s["checked_at"], s["qr"], s["expected"], s["reread"],
            s["verify_state"], s["verify_reason"], s["verify_folder"],
            *(_frequency(s, k).get(name) for name in _FREQUENCY for k in _CHANNELS),
        )))


class Store:
    def __init__(self, root, *, deferred=False):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "m1.sqlite3"
        self.warning = ""
        self.deferred = deferred
        with self._db(initialize=True) as db:
            db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS batches (
                    trigger_id TEXT PRIMARY KEY NOT NULL, cycle INTEGER UNIQUE NOT NULL,
                    day TEXT NOT NULL, started TEXT NOT NULL, config TEXT NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('BUSY','DONE','ACK')),
                    folder TEXT NOT NULL DEFAULT '', elapsed_ms REAL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS one_active ON batches((1)) WHERE state!='ACK';
                CREATE INDEX IF NOT EXISTS by_day ON batches(day);
                CREATE TABLE IF NOT EXISTS slots (
                    cycle INTEGER NOT NULL REFERENCES batches(cycle), slot INTEGER NOT NULL CHECK(slot BETWEEN 1 AND 8),
                    data TEXT NOT NULL, PRIMARY KEY(cycle,slot)
                );
                CREATE TABLE IF NOT EXISTS checks (
                    request_id TEXT PRIMARY KEY NOT NULL, cycle INTEGER NOT NULL, slot INTEGER NOT NULL,
                    updated TEXT NOT NULL, data TEXT NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('BUSY','MATCH','HOLD','MISMATCH')),
                    FOREIGN KEY(cycle,slot) REFERENCES slots(cycle,slot)
                );
                CREATE INDEX IF NOT EXISTS by_slot ON checks(cycle,slot);
                CREATE INDEX IF NOT EXISTS interrupted ON checks(state) WHERE state='BUSY';
                CREATE TABLE IF NOT EXISTS days (
                    day TEXT PRIMARY KEY, revision INTEGER NOT NULL DEFAULT 1, published INTEGER NOT NULL DEFAULT 0,
                    passed INTEGER NOT NULL, failed INTEGER NOT NULL, hold INTEGER NOT NULL
                );
            """)
            for row in db.execute("SELECT data FROM checks WHERE state='BUSY'").fetchall():
                interrupted = dict(json.loads(row[0]), state="HOLD", reason="复核中断，请核对实物后重新复核")
                self._save_check(db, interrupted)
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
            raise OSError("一号机记录库操作失败，请检查磁盘和文件占用") from exc

    def begin(self, trigger_id, cycle, config):
        key = _key(trigger_id)
        _cycle(cycle)
        rows = _busy(config)
        with self._db(write=True) as db:
            if db.execute("SELECT 1 FROM batches WHERE trigger_id=? OR cycle=?", (key, cycle)).fetchone():
                raise ValueError("触发编号或批号已使用")
            if db.execute("SELECT 1 FROM batches WHERE state!='ACK'").fetchone():
                raise ValueError("上批尚未确认")
            now = _now()
            db.execute("INSERT INTO batches(trigger_id,cycle,day,started,config,state) VALUES(?,?,?,?,?,'BUSY')",
                       (key, cycle, now[:10], now, _json(config)))
            db.executemany("INSERT INTO slots(cycle,slot,data) VALUES(?,?,?)",
                           [(cycle, s["slot"], _json(s)) for s in rows])
            return _lookup(db, key)

    def finish(self, trigger_id, rows, folder="", elapsed_ms=None):
        return self._save(trigger_id, rows, folder, elapsed_ms, stage=False)

    def stage_print(self, trigger_id, rows, folder, elapsed_ms):
        """Commit measured values before sending. BUSY prevents result replay and ACK."""
        return self._save(trigger_id, rows, folder, elapsed_ms, stage=True)

    def _save(self, trigger_id, rows, folder, elapsed_ms, *, stage):
        if elapsed_ms is not None and (not _number(elapsed_ms) or elapsed_ms < 0):
            raise ValueError("批耗时无效")
        with self._db(write=True) as db:
            batch = _lookup(db, trigger_id)
            if not batch:
                raise ValueError("未找到锁定批次")
            results = _results(rows, batch["config"])
            if stage and (batch["state"] != "BUSY" or not batch["config"].get("print_enabled")
                          or batch["config"].get("manual") or any(r["print_value"] is None for r in results)
                          or any(r["status"] != "BUSY" for r in batch["rows"])):
                raise ValueError("仅可提交本次授权且已完整判定的 PLC 批次")
            if batch["state"] != "BUSY":
                if (batch["rows"] != results or batch["folder"] != str(folder)
                        or batch["elapsed_ms"] != elapsed_ms):
                    raise ValueError("本批已完成，禁止更改检测结果")
                return batch
            db.executemany("UPDATE slots SET data=? WHERE cycle=? AND slot=?",
                           [(_json(r), batch["cycle"], r["slot"]) for r in results])
            if stage:
                db.execute("UPDATE batches SET folder=?,elapsed_ms=? WHERE trigger_id=?",
                           (str(folder), elapsed_ms, trigger_id))
                return _lookup(db, trigger_id)
            db.execute("UPDATE batches SET state='DONE',folder=?,elapsed_ms=? WHERE trigger_id=?",
                       (str(folder), elapsed_ms, trigger_id))
            counts = Counter(r["status"] for r in results)
            db.execute("""INSERT INTO days(day,passed,failed,hold) VALUES(?,?,?,?)
                          ON CONFLICT(day) DO UPDATE SET revision=revision+1,passed=passed+excluded.passed,
                          failed=failed+excluded.failed,hold=hold+excluded.hold""",
                       (batch["started"][:10], counts["PASS"], counts["FAIL"], counts["HOLD"]))
            result = _lookup(db, trigger_id)
        self._sync()
        return result

    def batch(self, trigger_id):
        with self._db() as db:
            return _lookup(db, trigger_id)

    def active(self):
        with self._db() as db:
            return _batch(db, "WHERE state!='ACK'")

    def latest(self):
        with self._db() as db:
            return _batch(db, "ORDER BY rowid DESC LIMIT 1")

    def by_cycle(self, cycle):
        with self._db() as db:
            return _batch(db, "WHERE cycle=?", (_cycle(cycle),))

    def max_cycle(self):
        with self._db() as db:
            return db.execute("SELECT COALESCE(MAX(cycle),0) FROM batches").fetchone()[0]

    def ack(self, trigger_id, codes):
        if not isinstance(codes, list) or len(codes) != 8 or any(type(x) is not int or x not in (0, 1) for x in codes):
            raise ValueError("须逐位回送八个数字结果码")
        with self._db(write=True) as db:
            batch = _lookup(db, trigger_id)
            if (not batch or batch["state"] == "BUSY" or [r["code"] for r in batch["rows"]] != codes
                    or any(r["status"] == "HOLD" for r in batch["rows"])):
                raise ValueError("请核对原批号和八槽结果，待核批须在本机处理")
            if batch["state"] == "DONE":
                db.execute("UPDATE batches SET state='ACK' WHERE trigger_id=?", (trigger_id,))
                batch["state"] = "ACK"
            return batch

    def reset(self, trigger_id):
        with self._db(write=True) as db:
            batch = _lookup(db, trigger_id)
            if not batch or batch["state"] != "DONE" or not any(r["status"] == "HOLD" for r in batch["rows"]):
                raise ValueError("仅可复位本机已核对的待核批次")
            db.execute("UPDATE batches SET state='ACK' WHERE trigger_id=?", (trigger_id,))
            batch["state"] = "ACK"
            return batch

    def verification(self, request_id):
        with self._db() as db:
            row = db.execute("SELECT data FROM checks WHERE request_id=?", (_key(request_id),)).fetchone()
            return json.loads(row[0]) if row else None

    def last_verification(self):
        with self._db() as db:
            row = db.execute("SELECT data FROM checks ORDER BY rowid DESC LIMIT 1").fetchone()
            return json.loads(row[0]) if row else None

    def _save_check(self, db, record):
        key, cycle, slot = _key(record["request_id"]), _cycle(record["cycle"]), record["slot"]
        if type(slot) is not int or not 1 <= slot <= 8 or record["state"] not in ("BUSY", "MATCH", "HOLD", "MISMATCH"):
            raise ValueError("复核槽位或状态无效")
        batch = db.execute("SELECT day FROM batches WHERE cycle=? AND state!='BUSY'", (cycle,)).fetchone()
        if not batch:
            raise ValueError("未找到已完成的首测批次")
        prior = db.execute("SELECT data FROM checks WHERE request_id=?", (key,)).fetchone()
        if prior:
            old = json.loads(prior[0])
            if old == record:
                return
            if (old["state"] != "BUSY" or record["state"] == "BUSY"
                    or any(old[k] != record[k] for k in ("cycle", "slot", "qr", "expected"))):
                raise ValueError("本复核编号已使用，禁止修改原请求或复核结论")
            db.execute("UPDATE checks SET state=?,data=?,updated=? WHERE request_id=?",
                       (record["state"], _json(record), _now(), key))
        else:
            db.execute("INSERT INTO checks(request_id,cycle,slot,updated,data,state) VALUES(?,?,?,?,?,?)",
                       (key, cycle, slot, _now(), _json(record), record["state"]))
        db.execute("UPDATE days SET revision=revision+1 WHERE day=?", (batch[0],))

    def save_verification(self, record):
        fields = {"request_id", "cycle", "slot", "qr", "tag_id", "expected", "state", "reason", "folder"}
        if not isinstance(record, dict) or not fields.issubset(record):
            raise ValueError("复核记录字段不完整")
        with self._db(write=True) as db:
            self._save_check(db, record)
        self._sync()
        return record

    def stats(self, day):
        with self._db() as db:
            return _stats(db, day)

    def history(self, day, page=1):
        if type(page) is not int or page < 1:
            raise ValueError("页号无效")
        with self._db() as db:
            stats = _stats(db, day)
            pages = max(1, (stats["total"] + _PAGE_SIZE - 1) // _PAGE_SIZE)
            page = min(page, pages)
            rows = db.execute(_HISTORY + " ORDER BY b.rowid DESC,s.slot LIMIT ? OFFSET ?",
                              (day, _PAGE_SIZE, (page-1)*_PAGE_SIZE))
            return dict(rows=[_history(r) for r in rows], page=page, pages=pages, **stats)

    def csv(self, day):
        with self._db() as db, io.StringIO(newline="") as stream:
            _write_csv(db, _day(day), stream)
            return stream.getvalue().encode("utf-8-sig")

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
                directory.mkdir(exist_ok=True)
                with pending.open("x", encoding="utf-8-sig", newline="") as stream:
                    _write_csv(db, day, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
            with self._db(write=True) as db:
                if db.execute("UPDATE days SET published=? WHERE day=? AND published<?",
                              (marker[0], day, marker[0])).rowcount:
                    pending.replace(directory / "Inspection_Report.csv")
        finally:
            pending.unlink(missing_ok=True)

    def flush(self):
        try:
            with self._db() as db:
                days = db.execute("SELECT day FROM days WHERE revision>published ORDER BY day").fetchall()
            blocked = []
            for day, in days:
                try:
                    self._publish(day)
                except OSError:
                    blocked.append(day)
            self.warning = ("主库已保存，CSV 暂未更新，请关闭占用文件并重试：" + "、".join(blocked)
                            if blocked else "")
        except (OSError, ValueError, csv.Error):
            self.warning = "主库已保存，CSV 暂未更新，请检查文件占用和磁盘空间"
