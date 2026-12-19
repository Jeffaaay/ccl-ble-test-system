"""Project completed bench reports onto a small, read-only display schema."""
from datetime import datetime
import json
import math
from pathlib import Path
import re
import stat


SOURCES = {1: {"probe", "voltage", "rf", "combined"},
           2: {"HP_TCP"}, 3: {"ADAPTER", "CMW_SCPI", "MANUAL"}}
LIMIT = 30
MAX_BYTES = 8 * 1024 * 1024


def _stat(path):
    """Reject links and Windows junctions before descending into a directory."""
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise OSError("linked entry")
    return info


def _identifier(s):
    # A printed QR code may be a URL. Only display it as plain text.
    if not isinstance(s, str) or not s.isprintable():
        return None
    return s if len(s) <= 256 else s[:255] + "…"


def _text(s):
    # Never return arbitrary exceptions (these can include configuration paths).
    return None if isinstance(s, str) and ("\\" in s or "/" in s) else _identifier(s)


def _value(v):
    if type(v) in (int, float) and math.isfinite(v):
        return v
    return _text(v)


def _slot(machine, row, empty):
    number, status = row["slot"], row["status"]
    if type(number) is not int or not 1 <= number <= 8 or status not in ("OK", "NG", "HOLD"):
        raise ValueError
    item = dict(slot=number, status="EMPTY" if number in empty else status,
                reason=_text(row.get("reason")) or "详见本机报告")
    if machine == 1:
        fields = ("seq", "serial", "port", "rf_state", "min_v", "max_v")
        item.update({k: _value(row.get(k)) for k in fields})
        item["tag_id"] = _identifier(row.get("tag_id"))
        item["ohms"] = _value(row.get("pulse", {}).get("r_avg_ohm"))
        power = row.get("power_dbm") or {}
        item["power_dbm"] = {ch: _value(power.get(ch)) for ch in ("37", "38", "39")}
    elif machine == 2:
        values = row["values"]
        item.update({k: _value(values.get(k)) for k in ("channel", "volts", "ohms", "electrical")})
        cells = values.get("cells", [])
        if not isinstance(cells, list) or len(cells) > 2:
            raise ValueError
        item["cells"] = [_identifier(c) for c in cells]
    else:
        fields = ("port", "raw_dbm", "correction_db", "dbm", "channel", "field")
        item.update({k: _value(row["values"].get(k)) for k in fields})
        item["code"] = _identifier(row.get("code"))
    return item


def _project(path, machine, cycle, source):
    with path.open("rb") as f:
        raw = f.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError
    data = json.loads(raw.decode("utf-8-sig"))
    if (type(data["machine"]) is not int or type(data["cycle"]) is not int
            or data["machine"] != machine or data["cycle"] != cycle
            or data["mode" if machine == 1 else "source"] != source):
        raise ValueError
    started = datetime.fromisoformat(data["started" if machine == 1 else "started_utc"])
    empty = data.get("config", {}).get("empty", []) if machine == 2 else []
    rows = data["slots"]
    if machine == 1:
        if any(key != str(row["slot"]) for key, row in rows.items()):
            raise ValueError
        rows = rows.values()
    slots = [_slot(machine, row, empty) for row in rows]
    if (len(slots) != len({s["slot"] for s in slots})
            or (not slots) != (source == "probe")):
        raise ValueError
    return dict(cycle=cycle, source=source, started=started.isoformat(),
                elapsed_ms=_value(data.get("elapsed_ms")), error_count=len(data["errors"]),
                supplemented=path.name == "supplement.json",
                slots=sorted(slots, key=lambda s: s["slot"]))


def _matches(row, code):
    if "tag_id" in row:
        return code.casefold() == (row["tag_id"] or "").casefold()
    return code == row.get("code") or code in row.get("cells", [])


def field_history(root: Path, machine: int, cycle=None, code=""):
    """Read only existing machine reports. Never accept a client-supplied path."""
    records = dict(machine=machine, runs=[], skipped=0)
    base = root / ("m1" if machine == 1 else "m23")
    try:
        _stat(root)
        _stat(base)
    except FileNotFoundError:
        return records
    files = []
    for folder in base.iterdir():
        match = re.fullmatch(rf"M{machine}-([1-9][0-9]{{0,9}})-([A-Za-z_]+)-[0-9a-f]{{10,12}}", folder.name)
        if not match:
            continue
        batch, source = int(match[1]), match[2]
        if source not in SOURCES[machine] or cycle is not None and cycle != batch:
            continue
        try:
            if not stat.S_ISDIR(_stat(folder).st_mode):
                continue
            path = folder / "report.json"
            info = _stat(path)
            if machine == 2:
                try:
                    info = _stat(folder / "supplement.json")
                    path = folder / "supplement.json"
                except FileNotFoundError:
                    pass
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
                raise ValueError
            files.append((info.st_mtime_ns, path, batch, source))
        except FileNotFoundError:
            continue  # A running test has not saved its report yet.
        except (OSError, ValueError):
            records["skipped"] += 1
    for _, path, batch, source in sorted(files, reverse=True):
        try:
            run = _project(path, machine, batch, source)
            if code:
                run["matches"] = [s["slot"] for s in run["slots"] if _matches(s, code)]
                if not run["matches"]:
                    continue
            records["runs"].append(run)
            if len(records["runs"]) >= LIMIT:
                break
        except (OSError, AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
            records["skipped"] += 1
    return records
