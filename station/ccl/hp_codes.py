"""Local M2 cell scans. The initial electrical report is immutable."""

import json
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from uuid import uuid4

from .model import Piece
from .workflow import apply_cell_codes, valid_code


_write_lock = Lock()


def read_cells(cycle, active, codes, expected_count=None):
    if (not isinstance(codes, dict) or type(codes.get("cycle")) is not int
            or codes["cycle"] != cycle or not isinstance(codes.get("slots"), dict)):
        raise ValueError("电芯码文件批次或槽位不符")
    count = codes.get("cells_per_slot", expected_count or 2)
    if type(count) is not int or count not in (1, 2) or (expected_count and count != expected_count):
        raise ValueError("每槽应有 1 或 2 个电芯码，补码时须与本批设置一致")
    rows = {slot: [""] * count for slot in active}
    valid_slots = {str(s) for s in active}
    for key, values in codes["slots"].items():
        if key not in valid_slots:
            raise ValueError(f"电芯码槽位 {key} 为空槽或不在本批")
        if count == 1 and isinstance(values, str):
            values = [values]
        if (not isinstance(values, list) or len(values) != count
                or any(v != "" and (not valid_code(v) or len(v) > 256) for v in values)):
            raise ValueError(f"槽 {key} 需要 {count} 个电芯码，未扫码的位置用空字符串")
        rows[int(key)] = values.copy()
    return count, rows


def supplement(folder: Path, codes: dict) -> dict:
    """Add codes only to vacant positions of the same cycle, without retriggering the HP."""
    with _write_lock:
        target = folder / "supplement.json"
        original = json.loads((folder / "report.json").read_text(encoding="utf-8"))
        report = json.loads(target.read_text(encoding="utf-8")) if target.exists() else original
        if (original.get("machine") != 2 or original.get("errors")
                or any(report.get(k) != original.get(k)
                       for k in ("machine", "cycle", "started_utc", "source", "config"))):
            raise ValueError("仅可补录本批已完成电测的二号机记录")
        pieces = {row["slot"]: Piece(**row) for row in report["slots"]}
        if list(pieces) != list(range(1, 9)) or len(report["slots"]) != 8:
            raise ValueError("二号机需保留原始八槽记录")
        empty = report["config"].get("empty", [])
        active = {s: p for s, p in pieces.items() if s not in empty}
        count, incoming = read_cells(report["cycle"], active, codes, report.get("cells_per_slot"))
        existing = {s: p.values.get("cells", [""] * count) for s, p in active.items()}
        used = {c for cells in existing.values() for c in cells if c}
        additions = []
        for slot, cells in incoming.items():
            old = existing[slot]
            if not isinstance(old, list) or len(old) != count:
                raise ValueError(f"槽 {slot} 旧码数量与本批设置不一致")
            for index, code in enumerate(cells):
                if not code or code == old[index]:
                    continue
                if old[index]:
                    raise ValueError(f"槽 {slot} 第 {index + 1} 码已有记录，禁止覆盖")
                if code in used:
                    raise ValueError(f"槽 {slot} 第 {index + 1} 码重复，请核查原槽位")
                used.add(code)
                old[index] = code
                additions.append([slot, index + 1])
        if not additions:
            raise ValueError("没有新增电芯码")
        apply_cell_codes(active, existing, count)
        report["slots"] = [asdict(p) for p in pieces.values()]
        report["cells_per_slot"] = count
        report.setdefault("supplements", []).append({
            "utc": datetime.now(timezone.utc).isoformat(), "positions": additions,
        })
        tmp = folder / f".supplement-{uuid4().hex}.tmp"
        tmp.write_text(json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(target)
        return report
