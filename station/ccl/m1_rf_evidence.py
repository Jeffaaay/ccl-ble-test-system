from collections import defaultdict
import re

from . import id_reader
from .ble import parse_cmp180_response


DUPLICATE_REASON = "广播重复，请核查串读或旧数据"
STALE_REASON = id_reader.STALE_SLOT_REASON
# Only the manual ID-only mode explains the waveform check in the slot's reason line.
_ID_ONLY_REASON = id_reader.BASE_SLOT_REASON


def _evidence(attempt):
    corrected = id_reader.trace_evidence(attempt)
    if corrected is not None:
        # The ID came from the capture's own trace, or DPAYload is known to be old for this
        # capture. The raw DPAYload text is then no evidence of what this slot broadcast.
        yield from corrected
        return
    code = attempt.get("reliability")
    if attempt.get("power_unavailable"):
        return
    if code is not None and (type(code) is not int or code not in (0, 99)):
        return
    raw = attempt.get("raw") or {}
    try:
        if "dpayload" in raw:
            text = raw["dpayload"]
            if not isinstance(text, str):
                return
            status, sep, body = text.partition(",")
            if not sep or status.strip() not in ("0", "99", "099"):
                return
            data = parse_cmp180_response("0," + body)
        elif code in (0, 99):
            record = attempt.get("temperature_diagnostic") or attempt
            if "corrected_hex" not in record:
                address = record.get("mac_address")
                if isinstance(address, str) and re.fullmatch(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", address):
                    yield bytes.fromhex(address.replace(":", ""))[::-1]
                return
            data = bytes.fromhex(record.get("corrected_hex", ""))
        else:
            return
    except (ValueError, TypeError):
        return
    if len(data) == 26:
        yield data
        yield data[:6]


def mark_duplicates(report):
    sources = defaultdict(set)
    unsafe = set()
    for event in report["events"]:
        slot, = event["slots"]
        if "off_confirmed" in event and (not event["off_confirmed"] or event.get("idle") != "STATUS IDLE 0 0 0"):
            unsafe.add(slot)
        rf = event.get("rf")
        if not rf and event is report["events"][-1]:
            rf = report.get("rf_error")
        for channel in (rf or {}).get("channels", []):
            for attempt in [channel, *channel.get("history", ())]:
                for key in _evidence(attempt):
                    sources[key].add(slot)
    duplicates = {slot for slots in sources.values() if len(slots) > 1 for slot in slots}
    for key, part in report["slots"].items():
        if int(key) in duplicates:
            part.update(rf_duplicate=True, status="HOLD")
            if int(key) not in unsafe:
                part["reason"] = DUPLICATE_REASON
    try:
        _mark_stale(report)
    except Exception as exc:  # never lose a finished batch over the annotation
        report["id_guard_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"


def _mark_stale(report):
    """Hold a slot whose ID was withdrawn because the instrument repeated an old broadcast."""
    events = report["events"]
    for event in events:
        rf = event.get("rf")
        if not isinstance(rf, dict) and event is events[-1]:
            rf = report.get("rf_error")
        guard = rf.get("id_guard") if isinstance(rf, dict) else None
        if not isinstance(guard, dict) or not isinstance(event.get("slots"), list) or len(event["slots"]) != 1:
            continue
        slot = event["slots"][0]
        part = report["slots"].get(slot, report["slots"].get(str(slot)))
        if not isinstance(part, dict):
            continue
        if guard.get("stale"):
            part.update(status="HOLD", reason=STALE_REASON, rf_duplicate=True, rf_stale=True)
            continue
        note, reason = guard.get("note") or "", part.get("reason")
        if note and isinstance(reason, str) and reason.startswith(_ID_ONLY_REASON) and note not in reason:
            part["reason"] = f"{reason} · {note}"
