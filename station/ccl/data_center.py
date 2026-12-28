"""Read-only access to the saved test records for the data page.

Nothing here writes to a database or a record. Every query opens its own read-only connection,
so browsing never waits for, or holds up, a running batch. The tables are those of m1_store and
m2_store. The page can also ask this PC to open a data folder in the file manager.
"""

from collections import Counter
import csv
from datetime import date
import io
import json
import os
from pathlib import Path
import re
import sqlite3
from urllib.parse import parse_qs

from . import m1_store, m2_store

PAGE_SIZE = 50
FOUND_LIMIT = 200
DAYS_LIMIT = 120
# A summary or an export covers at most this many days, and reads at most this many unqualified records.
RANGE_DAYS = 92
FAILURES_LIMIT = 200_000
STORES = {1: ("Machine1_Inspection", "m1.sqlite3", m1_store), 2: ("Machine2_Inspection", "inspection.sqlite3", m2_store)}
NAMES = {1: "一号机 · 蓝牙与电压", 2: "二号机 · 电池电检"}
# Raw files: machine 1 keeps one folder per batch (report, waveforms), machines 2 and 3 share one.
RAW = {1: "m1", 2: "m23"}
# The stored history query up to its final WHERE (the earlier one belongs to the re-check subquery).
_M1_SELECT = m1_store._HISTORY.rsplit("WHERE", 1)[0]
_M1_FOLDER = re.compile(r"M1-[1-9][0-9]{0,9}-combined-[0-9a-f]{12}")
_SVG = re.compile(r"slot-[1-8]-[A-Za-z0-9_.-]{1,40}\.svg")
# Reason groups for the summary. Each is matched against the reason text the stations write themselves
# (m1_inspection, m1_live.evaluate, cmp180_analysis.judge, pulse_analysis, m2_line.decide).
_M1_REASONS = (
    ("压降电阻超限", ("压降计算电阻超限", "压降电阻偏高")),
    ("电压越限", ("电压越限", "电压偏低", "电压偏高")),
    ("射频功率超限", ("power_dbm", "功率偏低", "功率偏高")),
    ("射频频率超限", ("freq_", "频率准确度", "频率漂移", "频偏")),
    ("蓝牙未读全", ("未取得同一标签", "无有效读数", "未触发")),
    ("电压波形异常", ("未检测到有效电压", "电压为负", "疑似工频干扰", "波形异常")),
    ("压降脉冲不足", ("有效脉冲", "未捕获压降脉冲", "有效压降组数不足")),
    ("标签编号重复", ("编号重复",)),
)
_M2_REASONS = (
    ("缺电池", ("缺电池",)),
    ("缺码", ("两个码均未识别", "仅识别一个码")),
    ("二维码重复", ("二维码重复",)),
    ("无有效读数", ("无有效读数",)),
    # Since v0.4.24 the reason says which way and by how much. Older records say 越限 (see reason_groups).
    ("电压越限", ("电压偏低", "电压偏高")),
    ("内阻越限", ("内阻偏低", "内阻偏高")),
)
OTHER_REASON = "其他"


def database(results, machine):
    folder, name, _ = STORES[machine]
    return Path(results) / folder / name


def _connect(path):
    """Open an existing record file for reading. A missing file is not created."""
    if not path.is_file():
        return None
    try:
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        db.row_factory = sqlite3.Row
        return db
    except sqlite3.Error as exc:
        raise OSError("记录库无法打开，请检查磁盘和文件占用") from exc


def _query(results, machine, work):
    db = _connect(database(results, machine))
    if db is None:
        return None
    try:
        with db:
            return work(db)
    except sqlite3.Error as exc:
        raise OSError("记录库读取失败，请检查磁盘和文件占用") from exc
    finally:
        db.close()


def _day(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("请选择日期")
    date.fromisoformat(value)
    return value


def _page(value):
    if not re.fullmatch(r"[1-9][0-9]{0,5}", value):
        raise ValueError("页号无效")
    return int(value)


def overview(results):
    """Where the data is, and the day totals of each machine that has records on this PC."""
    results = Path(results)
    today = date.today().isoformat()
    machines = []
    for machine, (folder, name, store) in STORES.items():
        def work(db, store=store, machine=machine):
            keys = "passed,failed,hold" + (",waiting,busy" if machine == 2 else "")
            days = [dict(row) for row in db.execute(f"SELECT day,{keys} FROM days ORDER BY day DESC LIMIT ?", (DAYS_LIMIT,))]
            return dict(today=store._stats(db, today), days=days)
        path = results / folder / name
        info = dict(machine=machine, name=NAMES[machine], folder=str(path.parent), database=str(path),
                    raw=str(results / RAW[machine]), exists=path.is_file(), today=None, days=[], error="")
        try:
            found = _query(results, machine, work)
            if found:
                info.update(found)
        except OSError as exc:
            info["error"] = str(exc)
        machines.append(info)
    return dict(results=str(results), today=today, machines=machines)


def _m1_row(row):
    item = m1_store._history(row)
    item.update(folder=row["folder"], elapsed_ms=row["elapsed_ms"])
    return item


def m1_records(results, *, day=None, cycle=None, tag=None, page=1):
    """Machine 1 slot records of one day, of one batch number, or carrying one tag ID."""
    def work(db):
        if day is not None:
            stats = m1_store._stats(db, day)
            pages = max(1, (stats["total"] + PAGE_SIZE - 1) // PAGE_SIZE)
            current = min(page, pages)
            rows = db.execute(_M1_SELECT + " WHERE b.day=? AND b.state!='BUSY' ORDER BY b.rowid DESC,s.slot LIMIT ? OFFSET ?",
                              (day, PAGE_SIZE, (current - 1) * PAGE_SIZE))
            return dict(rows=[_m1_row(r) for r in rows], page=current, pages=pages, **stats)
        if cycle is not None:
            rows = db.execute(_M1_SELECT + " WHERE b.cycle=? AND b.state!='BUSY' ORDER BY s.slot", (cycle,))
            return dict(rows=[_m1_row(r) for r in rows], page=1, pages=1)
        rows = db.execute(_M1_SELECT + " WHERE b.state!='BUSY' AND instr(s.data, ?)>0 ORDER BY b.rowid DESC,s.slot LIMIT ?",
                          (tag, FOUND_LIMIT * 4))
        found = [item for item in map(_m1_row, rows)
                 if tag in str(item.get("tag_id", "")).lower()
                 or any(tag in str(v).lower() for v in item.get("observed_ids", ()))]
        return dict(rows=found[:FOUND_LIMIT], page=1, pages=1, limited=len(found) > FOUND_LIMIT)
    return _query(results, 1, work) or dict(rows=[], page=1, pages=1, missing=True)


def m2_records(results, *, day=None, cycle=None, qr=None, page=1):
    """Machine 2 product records of one day, of one batch number, or carrying one QR code."""
    def work(db):
        if cycle is not None:
            rows = db.execute(m2_store._PRODUCTS + " WHERE b.cycle=? ORDER BY p.slot", (cycle,))
            return dict(rows=[m2_store._product(r) for r in rows], page=1, pages=1)
        if day is not None:
            stats = m2_store._stats(db, day)
            size = stats["total"] + stats.get("cleared", 0) + stats.get("retested", 0)
            pages = max(1, (size + PAGE_SIZE - 1) // PAGE_SIZE)
            current = min(page, pages)
            rows = db.execute(m2_store._DAILY + " ORDER BY 1 DESC LIMIT ? OFFSET ?", (day, PAGE_SIZE, (current - 1) * PAGE_SIZE))
            return dict(rows=[m2_store._product(r) for r in rows], page=current, pages=pages, **stats)
        rows = db.execute(m2_store._PRODUCTS + " WHERE instr(qr1, ?)>0 OR instr(qr2, ?)>0 ORDER BY p.id DESC LIMIT ?",
                          (qr, qr, FOUND_LIMIT + 1)).fetchall()
        return dict(rows=[m2_store._product(r) for r in rows[:FOUND_LIMIT]], page=1, pages=1, limited=len(rows) > FOUND_LIMIT)
    return _query(results, 2, work) or dict(rows=[], page=1, pages=1, missing=True)


def export(results, machine, day):
    """The day's report in the same columns as the workbench export."""
    store = STORES[machine][2]

    def work(db):
        with io.StringIO(newline="") as stream:
            store._write_csv(db, day, stream)
            return stream.getvalue().encode("utf-8-sig")
    data = _query(results, machine, work)
    if data is None:
        raise ValueError("本机没有这台设备的记录")
    return data


def _range(first, last):
    first, last = _day(first), _day(last)
    span = (date.fromisoformat(last) - date.fromisoformat(first)).days
    if span < 0:
        raise ValueError("起始日期不能晚于结束日期")
    if span >= RANGE_DAYS:
        raise ValueError(f"日期范围最多 {RANGE_DAYS} 天")
    return first, last


def reason_groups(machine, reason):
    """The summary groups one unqualified record belongs to. A record may have several reasons."""
    reason = reason if isinstance(reason, str) else ""
    found = [name for name, marks in (_M1_REASONS if machine == 1 else _M2_REASONS)
             if any(mark in reason for mark in marks)]
    if machine == 2 and "越限" in reason:
        # m2_line.decide writes 电压越限, 内阻越限 or 电压、内阻越限.
        measured = reason.split("越限", 1)[0]
        found.extend(name + "越限" for name in ("电压", "内阻") if name in measured)
    return found or [OTHER_REASON]


def _unqualified(db, machine, first, last):
    """(slot, status, reason, count) of every record of the range that is not a pass."""
    if machine == 1:
        # Slot results are stored as compact JSON. A pass is skipped in SQL, the few others are read here.
        rows = db.execute("""SELECT s.slot, s.data FROM batches b JOIN slots s ON s.cycle=b.cycle
                              WHERE b.day BETWEEN ? AND ? AND b.state!='BUSY'
                                AND instr(s.data, '"status":"PASS"')=0 LIMIT ?""", (first, last, FAILURES_LIMIT + 1))
        for row in rows:
            data = json.loads(row["data"])
            yield row["slot"], data.get("status"), data.get("reason"), 1
    else:
        # Debug re-tests are kept out, as they are kept out of the day totals.
        yield from db.execute("""SELECT p.slot, p.status, p.reason, COUNT(*) FROM products p
                                   LEFT JOIN retest_batches r ON p.trigger_id=r.trigger_id
                                  WHERE p.day BETWEEN ? AND ? AND r.trigger_id IS NULL
                                    AND p.status IN ('FAIL','HOLD') GROUP BY 1,2,3""", (first, last))


def summary(results, machine, first, last):
    """Day totals, unqualified counts per slot and per reason group, over a range of days."""
    first, last = _range(first, last)
    store = STORES[machine][2]

    def work(db):
        days = [dict(day=day, **store._stats(db, day)) for day, in
                db.execute("SELECT day FROM days WHERE day BETWEEN ? AND ? ORDER BY day", (first, last)).fetchall()]
        slots = {n: dict(slot=n, failed=0, hold=0) for n in range(1, 9)}
        reasons, read = Counter(), 0
        for slot, status, reason, count in _unqualified(db, machine, first, last):
            read += count if machine == 1 else 0
            if read > FAILURES_LIMIT:
                break
            if slot not in slots or status not in ("FAIL", "HOLD"):
                continue
            slots[slot]["failed" if status == "FAIL" else "hold"] += count
            if status == "FAIL":
                for name in reason_groups(machine, reason):
                    reasons[name] += count
        keys = ("total", "passed", "failed", "hold") + (("waiting", "busy") if machine == 2 else ())
        return dict(days=days, total={key: sum(d.get(key, 0) for d in days) for key in keys},
                    slots=list(slots.values()), limited=read > FAILURES_LIMIT,
                    reasons=[dict(name=name, count=count) for name, count in
                             sorted(reasons.items(), key=lambda item: (item[0] == OTHER_REASON, -item[1], item[0]))])
    found = _query(results, machine, work)
    if found is None:
        found = dict(days=[], total={}, slots=[], reasons=[], limited=False, missing=True)
    return dict(found, machine=machine, first=first, last=last)


def export_range(results, machine, first, last):
    """Every day of the range in one file, in the columns of the day report."""
    first, last = _range(first, last)
    store = STORES[machine][2]

    def work(db):
        days = [day for day, in
                db.execute("SELECT day FROM days WHERE day BETWEEN ? AND ? ORDER BY day", (first, last)).fetchall()]
        with io.StringIO(newline="") as out:
            csv.writer(out).writerow(store._HEADER)
            for day in days:
                with io.StringIO(newline="") as one:
                    store._write_csv(db, day, one)
                    out.write(one.getvalue().split("\r\n", 1)[1])
            return out.getvalue().encode("utf-8-sig")
    data = _query(results, machine, work)
    if data is None:
        raise ValueError("本机没有这台设备的记录")
    return data


def batch_folder(results, cycle):
    """The raw-record folder of one machine 1 batch, or None. Only names this program wrote are used."""
    def work(db):
        row = db.execute("SELECT folder FROM batches WHERE cycle=?", (cycle,)).fetchone()
        return row["folder"] if row else ""
    name = _query(results, 1, work) or ""
    if not _M1_FOLDER.fullmatch(name):
        return None
    folder = Path(results) / RAW[1] / name
    return folder if folder.is_dir() else None


def waveform(results, cycle, slot):
    """The saved voltage waveform picture of one slot, as SVG bytes, or None.

    The picture is filed under the JS320 channel that measured the slot. That number differs from
    the slot number whenever the wiring table is not in order, so it is read from the slot's record.
    """
    folder = batch_folder(results, cycle)
    if folder is None:
        return None

    def work(db):
        row = db.execute("SELECT data FROM slots WHERE cycle=? AND slot=?", (cycle, slot)).fetchone()
        try:
            return json.loads(row["data"]).get("channel") if row else None
        except (ValueError, AttributeError):
            return None
    channel = _query(results, 1, work)
    if type(channel) is not int or not 1 <= channel <= 8:
        return None
    for path in sorted(folder.glob(f"slot-{channel}-*.svg")):
        if _SVG.fullmatch(path.name) and path.is_file() and path.stat().st_size <= 4_000_000:
            return path.read_bytes()
    return None


def _one(args, allowed):
    if not set(args) <= allowed or any(len(v) != 1 for v in args.values()):
        raise ValueError("请核对查询条件")
    return {key: value[0] for key, value in args.items()}


def _cycle(value):
    if not re.fullmatch(r"[1-9][0-9]{0,9}", value) or int(value) > 2147483647:
        raise ValueError("批号应为正整数")
    return int(value)


def get(handler):
    """Serve the data page and its read-only queries."""
    results = handler.server.results
    path, _, query = handler.path.partition("?")
    if path == "/data":
        return handler.page("data")
    try:
        args = parse_qs(query, strict_parsing=True, keep_blank_values=True, max_num_fields=4) if query else {}
        if path == "/data/overview":
            _one(args, set())
            server = handler.server
            mode = getattr(server, "mode", "")
            return handler.reply(dict(overview(results), token=server.panel.token, version=getattr(server, "version", ""),
                                      machine={"combined": 1, "hp": 2}.get(mode, 0),
                                      line={"combined": "/m1", "hp": "/m2"}.get(mode, "")))
        if path == "/data/m1":
            a = _one(args, {"day", "cycle", "tag", "page"})
            page = _page(a.pop("page", "1"))
            if len(a) != 1:
                raise ValueError("请按日期、批号或标签 ID 之一查询")
            if "day" in a:
                return handler.reply(m1_records(results, day=_day(a["day"]), page=page))
            if "cycle" in a:
                return handler.reply(m1_records(results, cycle=_cycle(a["cycle"])))
            tag = re.sub(r"[\s:.-]", "", a["tag"]).lower()
            if not re.fullmatch(r"[0-9a-f]{4,12}", tag):
                raise ValueError("标签 ID 请输入 4 至 12 位十六进制字符")
            return handler.reply(m1_records(results, tag=tag))
        if path == "/data/m2":
            a = _one(args, {"day", "cycle", "qr", "page"})
            page = _page(a.pop("page", "1"))
            if len(a) != 1:
                raise ValueError("请按日期、批号或二维码之一查询")
            if "day" in a:
                return handler.reply(m2_records(results, day=_day(a["day"]), page=page))
            if "cycle" in a:
                return handler.reply(m2_records(results, cycle=_cycle(a["cycle"])))
            qr = a["qr"].strip()
            if not 3 <= len(qr) <= 256 or not qr.isprintable():
                raise ValueError("二维码请输入至少 3 个字符")
            return handler.reply(m2_records(results, qr=qr))
        if path == "/data/wave":
            a = _one(args, {"cycle", "slot"})
            if not re.fullmatch(r"[1-8]", a.get("slot", "")):
                raise ValueError("槽位应为 1 至 8")
            wave = waveform(results, _cycle(a.get("cycle", "")), int(a["slot"]))
            if wave is None:
                return handler.reply({"error": "这一片没有保存电压波形"}, 404)
            return _send(handler, wave, "image/svg+xml; charset=utf-8", csp=True)
        if path == "/data/summary":
            a = _one(args, {"machine", "from", "to"})
            if a.get("machine") not in ("1", "2"):
                raise ValueError("请选择设备")
            return handler.reply(summary(results, int(a["machine"]), a.get("from"), a.get("to")))
        if path == "/data/export":
            a = _one(args, {"machine", "day", "from", "to"})
            if a.get("machine") not in ("1", "2"):
                raise ValueError("请选择设备")
            if "day" in a:
                if len(a) != 2:
                    raise ValueError("请按一天或起止日期之一导出")
                day = _day(a["day"])
                payload = export(results, int(a["machine"]), day)
                name = f"Inspection_Report-M{a['machine']}-{day}.csv"
            else:
                first, last = _range(a.get("from"), a.get("to"))
                payload = export_range(results, int(a["machine"]), first, last)
                name = f"Inspection_Report-M{a['machine']}-{first}_{last}.csv"
            return _send(handler, payload, "text/csv; charset=utf-8", download=name)
    except (KeyError, ValueError, TypeError, OverflowError, OSError) as exc:
        message = str(exc) if isinstance(exc, (ValueError, OSError)) and str(exc) else "请核对查询条件和本机记录"
        return handler.reply({"error": message}, 400)
    return handler.reply({}, 404)


def _send(handler, payload, kind, *, download="", csp=False):
    handler.send_response(200)
    handler.send_header("Content-Type", kind)
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("Cache-Control", "no-store")
    if csp:
        handler.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'")
    if download:
        handler.send_header("Content-Disposition", f'attachment; filename="{download}"')
    handler.send_header("Content-Length", str(len(payload)))
    handler.end_headers()
    return handler.wfile.write(payload)


def folders(results):
    results = Path(results)
    return {"results": results, "m1": results / STORES[1][0], "m2": results / STORES[2][0],
            "raw1": results / RAW[1], "raw23": results / RAW[2]}


def open_folder(desk, data, launch=None):
    """Show one data folder in this PC's file manager. Only folders of the record tree qualify."""
    target = data.get("target")
    if target == "batch":
        cycle = data.get("cycle")
        if type(cycle) is not int or not 1 <= cycle <= 2147483647:
            raise ValueError("批号应为正整数")
        path = batch_folder(desk.results, cycle)
        if path is None:
            raise ValueError("这一批没有保存原始记录文件夹")
    else:
        path = folders(desk.results).get(target)
        if path is None:
            raise ValueError("请选择要打开的数据文件夹")
        if not path.is_dir():
            raise ValueError("这个文件夹还没有数据：" + str(path))
    launch = launch or getattr(os, "startfile", None)
    opened = False
    if launch is not None:
        try:
            launch(str(path))
            opened = True
        except OSError:
            opened = False
    return dict(ok=True, path=str(path), opened=opened)
