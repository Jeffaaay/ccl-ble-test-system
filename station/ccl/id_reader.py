"""Tag IDs that do not depend on the CMP180 "DPAYload" result alone.

Background (field data of 2026-12-24): after an RF2.x port has been used, the instrument stops
refreshing DPAYload.  It keeps answering with the last payload it decoded before that, or with "0,0",
or with "0,NCAP,NCAP" - reliability 0, "No error", for every port, even after *RST.  Power and
modulation results stay live.  The station's first test uses RF2.1-RF2.3 in every batch, so without
this module every batch after the first would report old or no IDs.

What this module adds to every CMP180 measurement (ccl.cmp180_live.CMP180 calls it; waveform=False
gives the plain driver):

1. After the three original reads of a capture it also fetches the frequency-deviation trace of the
   same capture.  ccl/fdev.py recovers the packet from the trace and checks the packet's own CRC.  A
   CRC-checked packet is what was really on air, so it wins over DPAYload when the two differ, and it
   is used when DPAYload is empty.
2. A broadcast only counts once.  The tags increase a counter with every advertising event, so two
   captures never carry the same 26 bytes.  A payload that repeats inside one port measurement, or
   that was already seen in an earlier measurement (last 10 minutes), is old data: its ID is not
   reported and the slot is held with a clear reason.  Exception: a payload that was CRC-checked from
   the traces of two different channels in the same measurement was received twice from the air
   (each channel has its own whitening, so one old trace cannot pass on two channels); it is fresh
   even if it repeats - that would be a tag whose broadcast does not change.
3. "0,NCAP,NCAP" from DPAYload means "nothing decoded" instead of ending the whole batch.

History: v0.4.18/v0.4.19 attached this to the manual ID-only mode ("仅验读码") only, as an add-on to the
packaged program.  Since v0.4.20 it is part of the driver and applies to every mode that reads a tag:
ID-only, RF-only, the combined test (manual and PLC batches) and the ninth-path re-check.

Two things differ between the modes:

* Time.  The combined test measures inside the selector's hardware window (m1_live.HOLD_S); CMP180.measure
  is then called with hard_budget=True.  There the extra read has to fit into the time that is left:
  its wait is cut to that time, it is skipped ("no_time") when too little is left for it, and decoding
  stops trying further sampling rates once that time is used up.  Everywhere else the extra reads do not
  count against the port's time budget.
* ID-only reading additionally asks the instrument which advertiser address it detected (kept as it was
  in v0.4.19; the address is recorded, never used for the ID), and it explains the outcome in the slot's
  reason line.  The other modes keep their reason texts.

The extra queries are sent strictly one question / one answer.  v0.4.18 sent "*IDN?" right behind a
first-time query to learn at once whether the instrument knows it.  A real CMP180 keeps the IEEE 488.2
rule: a new message arriving before the pending answer has gone out drops that answer with -410
"Query interrupted".  In the field (2026-12-24) all 12 first-time queries were lost that way.  A query
is sent alone and nothing follows until its reply line is complete or its time is up.

Fail-safe: every extra read is bounded and never raises into the measurement unless the instrument
has stopped answering.  A reply is waited for 1.5 s (trace) or 0.6 s (address); 4 s while the query has
never been answered, because its real speed is not known yet, and afterwards up to 4 s if its answers
have been slow (2.5 times the slowest one).  Only a query that gets no reply in time costs time, so only
that switches it off: twice in a row, and reading continues on DPAYload alone, plus rule 2.  It is tried
again at the start of a port measurement, at most once a minute (a query that has never been answered:
four more times, then no more), so it comes back by itself after the instrument has been restarted.  A
query the instrument does not know (a command error, never answered) and a query that left the
conversation out of step stay off until the program is restarted.  A reply that arrives together with
an entry in the instrument's error queue is kept for analysis but not used for the ID; it does not
switch anything off.

Records: every trace reply is recorded in report.json (result["fdev"]): length, time, errors, first and
last characters, the samples in compact form, and the exact reply text for the first traces of a run and
for every trace that does not decode.  stored_packet() reads such a record back; the offline follow-up
(ccl/m1_followup.py) uses it to re-check an ID that came from the trace.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import math
import re
import struct
import threading
import zlib
from collections import Counter, OrderedDict
from time import monotonic

from . import cmp180_routing as routes, fdev
from .cmp180_analysis import FREQUENCIES, MissedBurst, decide, judge
from .cmp180_analysis import parse_payload as _strict_parse_payload

TRACE_QUERY = 'FETCh:BLUetooth:MEAS:MEValuation:TRACe:FDEViation:CURRent?'
ADDRESS_QUERY = 'FETCh:BLUetooth:MEAS:ISIGnal:ADETected:AADDress:LENergy:LE1M?'
ERROR_QUERY = 'SYSTem:ERRor?'
RESYNC_QUERY = '*IDN?'          # sent only after an extra query got no reply in time (never together with it)

TRACE_SECONDS = 1.5             # time allowed for the trace reply
ADDRESS_SECONDS = 0.6
FIRST_SECONDS = 4.0             # time allowed while a query has never been answered (its real speed is not known yet);
                                # afterwards 2.5 times its slowest answer so far, between the two values above and this
RECOVER_SECONDS = 2.5           # time allowed to get back in step after a missing reply
TRACE_LIMIT = 1 << 20           # characters
MAX_FAILURES = 2                # missing replies in a row before an extra query is switched off
RETRY_SECONDS = 60.0            # a switched-off query is tried again no sooner than this
REPROBES_NEVER_WORKED = 4       # a query that never got an answer is tried again this many times, then left off
SAMPLES_PER_SYMBOL = (4, 8, 2, 16, 10, 5, 20, 1, 3, 6, 12)
FULL_SEARCHES = 8               # captures on which every sampling rate may be tried before settling on 4
MEMORY_SECONDS = 600.0          # how long a payload is remembered (the tags' counter wraps after about 65 min)
MEMORY_ENTRIES = 4096
KEEP_TRACES = 6                 # traces stored per port measurement when everything agrees
KEEP_TRACES_ODD = 12            # ... plus those that did not decode or did not agree, up to this total
RAW_FIRST = 3                   # the exact reply text is stored for the first traces of a program run ...
KEEP_RAW = 12                   # ... and for traces that did not decode or came with errors, up to this many per port
STORE_BUDGET = 400_000          # characters of stored trace data per port measurement (report.json is read back with an 8 MiB limit)
DECODE_SECONDS = 0.8            # time one capture may spend trying further sampling rates
HARD_MARGIN_SECONDS = 0.05      # hard time budget: time kept free at the end of the port measurement ...
HARD_CHANNEL_SECONDS = 0.07     # ... and for each channel that is still to be captured (the driver's own figures)
HARD_MIN_SECONDS = 0.06         # hard time budget: with less than this left for the reply, the trace is not asked for
TAG_PAYLOAD_BYTES = 26

STALE_SLOT_REASON = '仪器返回旧广播，编号不可信。请重启 CMP180 后重测'
STALE_RESULT_NOTE = '广播内容未更新（疑似仪器旧数据），未计入确认'
NOTE_TRACE_USED = '仪器直读与波形不一致，编号取自波形（CRC 通过）'
NOTE_TRACE_FILLED = '仪器未给出广播内容，编号取自波形（CRC 通过）'
NOTE_TRACE_MATCH = '波形校验通过（%d 个频道）'
NOTE_TRACE_FAILED = '波形未解出，按仪器直读'
NOTE_OTHER_DEVICE = '波形里是其他设备的广播，未读到本标签'
NOTE_TRACE_OFF = '波形读取不可用，按仪器直读'
BASE_SLOT_REASON = '仅核对蓝牙读码，未补偿，不作功率验收'

_ERROR_LINE = re.compile(r'\s*([+-]?\d+)\s*,\s*"(.*)"\s*')
_NOTHING_DECODED = re.compile(r'\s*([^,]*),\s*(NCAP|NAV|INV|0)\s*(?:,\s*(?:NCAP|NAV|INV)\s*)+', re.I)


class _Shared:
    """Process-wide knowledge.  Reset only by restarting the program."""

    def __init__(self):
        self.lock = threading.Lock()
        self.enabled = {'trace': True, 'address': True}
        self.failures = {'trace': 0, 'address': 0}          # replies missing in a row
        self.ever_worked = {'trace': False, 'address': False}
        self.off_because = {}                                # 'no_reply' | 'unsupported' | 'fault'
        self.reprobes = {'trace': 0, 'address': 0}
        self.retry_at = {'trace': 0.0, 'address': 0.0}       # monotonic time before which it is not tried again
        self.asked = {'trace': 0, 'address': 0}
        self.slowest = {'trace': 0.0, 'address': 0.0}        # seconds the slowest answered read took
        self.answered = {'trace': 0, 'address': 0}
        self.disabled_reason = {}
        self.raw_stored = 0                 # traces of this run whose exact reply text was stored
        self.samples_per_symbol = None      # the rate that decoded last
        self.full_searches = 0
        self.seen = OrderedDict()           # payload hex -> (monotonic seconds, measurement number)
        self.measurements = 0


class ExtraReadFault(OSError):
    """An extra read left the conversation with the instrument out of step and it could not be recovered."""


_shared = _Shared()
_capture_state = threading.local()          # .active while a capture with the additions runs (parser leniency)


# --------------------------------------------------------------------------------------------- helpers
def _id_only(radio) -> bool:
    """True for sessions opened by the manual ID-only mode (it is the only caller that asks for rx_only)."""
    routing = getattr(radio, 'routing', None)
    return isinstance(routing, dict) and routing.get('rx_only') is True


def _hard(radio) -> bool:
    """True while the port measurement must end inside a fixed time window (the combined test)."""
    return getattr(radio, '_hard_budget', False) is True


def _clean(value):
    """JSON-safe copy: report.json is written with allow_nan=False."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(k): _clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    return str(value)


def _first_field(text) -> str:
    return text.partition(',')[0].strip() if isinstance(text, str) else ''


def instrument_payload(text):
    """DPAYload reply -> payload bytes, or None when it holds no byte list.  Bit strings are first-bit-first."""
    if not isinstance(text, str):
        return None
    fields = [f.strip() for f in text.strip().split(',')]
    if len(fields) < 3:
        return None
    out = bytearray()
    for field in fields[2:]:
        bits = field.strip('"')
        if len(bits) != 8 or set(bits) - {'0', '1'}:
            return None
        out.append(int(bits[::-1], 2))
    return bytes(out)


def as_dpayload_text(payload: bytes) -> str:
    """Payload bytes -> the text the instrument would send for them (input for the program's own parser)."""
    return '0,%d,%s' % (len(payload), ','.join('"%s"' % format(b, '08b')[::-1] for b in payload))


def pack_trace(values) -> str:
    """Trace values (Hz) -> base64(zlib(int16 little-endian, 100 Hz steps)).  -32768 marks "no number"."""
    words = []
    for v in values:
        if v is None or v != v:
            words.append(-32768)
        else:
            words.append(max(-32767, min(32767, int(round(v / 100.0)))))
    return base64.b64encode(zlib.compress(struct.pack('<%dh' % len(words), *words), 6)).decode('ascii')


def unpack_trace(text: str) -> list:
    """Inverse of pack_trace (for offline analysis of report.json)."""
    data = zlib.decompress(base64.b64decode(text))
    return [math.nan if w == -32768 else w * 100.0 for w in struct.unpack('<%dh' % (len(data) // 2), data)]


# ----------------------------------------------------------------------------------- extra SCPI queries
def _collect(sock, buffer, lines, deadline, sentinel, limit) -> bool:
    """Move complete reply lines from the socket into `lines`.

    sentinel=None: stop after the first complete line.  Otherwise stop at the line that equals the sentinel
    (it is not stored).  Returns False when the deadline passes first."""
    while True:
        while b'\n' in buffer:
            raw, _, rest = bytes(buffer).partition(b'\n')
            buffer[:] = rest
            text = raw.decode('ascii', errors='backslashreplace').rstrip('\r')
            if sentinel is None:
                lines.append(text)
                return True
            if text.strip() == sentinel:
                return True
            lines.append(text)
        left = deadline - monotonic()
        if left <= 0:
            return False
        sock.settimeout(left)
        try:
            chunk = sock.recv(65536)
        except TimeoutError:
            return False
        if not chunk:
            raise OSError('应答未结束，仪器已断开')
        buffer.extend(chunk)
        if len(buffer) > limit + 4096:
            raise ExtraReadFault('附加读取应答过长')


def _ask(radio, command: str, seconds: float, limit: int):
    """Send one extra query and return (reply or None, [instrument error texts], state).

    One question, one answer: the query is sent alone, and nothing else is sent until its reply line is
    complete or `seconds` have passed.
    state  'answered'  the reply came in time
           'late'      it had not come in time, but it was complete when the conversation was checked
           'timeout'   no reply
    Only after the time is up without a reply is "*IDN?" sent, once, to find out where the conversation
    stands.  Its answer is known, so whatever arrives before it belongs to the late query.  (If the
    instrument was still working on the answer, it drops it at that point and queues -410 - that is the
    instrument's rule, and it is why "*IDN?" must never be sent earlier.)
    Afterwards the error queue is read until it is empty, so the driver's own error check finds it clean.
    Raises OSError only when the instrument stops answering or the conversation cannot be brought back in step.
    """
    command = routes.for_instance(command, radio._instance)
    sock = radio._socket
    if sock is None:
        raise OSError('CMP180 未连接或连接已失效')
    sentinel = (radio.identity or '').strip()
    if not sentinel:
        raise OSError('附加读取需要已确认的仪器身份')
    start = monotonic()
    event = {'command': command, 'extra': True}
    radio._trace.append(event)
    lines, buffer, state = [], bytearray(), 'answered'
    try:
        if radio._unread_input():
            raise OSError('检测到非预期残留应答或断线')
        sock.settimeout(seconds)
        sock.sendall((command + '\n').encode('ascii'))
        if not _collect(sock, buffer, lines, start + seconds, None, limit):
            state = 'timeout'
            event['no_reply_after_s'] = seconds
            event['resync'] = RESYNC_QUERY
            sock.settimeout(RECOVER_SECONDS)
            sock.sendall((RESYNC_QUERY + '\n').encode('ascii'))
            if not _collect(sock, buffer, lines, monotonic() + RECOVER_SECONDS, sentinel, limit):
                raise ExtraReadFault('附加读取后未能恢复同步')
        if buffer:
            raise ExtraReadFault('附加读取后存在多余应答')
        errors = _drain_errors(radio, sock)
        replies = [line for line in lines if line.strip()]
        reply = replies[0] if len(replies) == 1 else None
        if reply is not None and not re.fullmatch(r'[ -~]+', reply):
            reply = None
            event['unreadable'] = True
        if state == 'timeout' and reply is not None:
            state = 'late'
        if errors:
            event['errors'] = errors
        if len(replies) > 1:
            event['lines'] = len(replies)
        event['state'] = state
        return reply, errors, state
    finally:
        event['ms'] = round((monotonic() - start) * 1000.0, 3)
        shown = next((line for line in lines if line.strip()), '')
        if shown:
            event['characters'] = len(shown)
            event['reply'] = shown if len(shown) <= 200 else '%s…（共 %d 字符）' % (shown[:120], len(shown))


def _drain_errors(radio, sock) -> list:
    """Read the instrument's error queue until it reports "No error"."""
    errors = []
    for _ in range(16):
        event = {'command': ERROR_QUERY, 'extra': True}
        radio._trace.append(event)
        start = monotonic()
        sock.settimeout(1.0)
        sock.sendall((ERROR_QUERY + '\n').encode('ascii'))
        buffer = bytearray()
        while b'\n' not in buffer:
            chunk = sock.recv(4096)
            if not chunk:
                raise OSError('应答未结束，仪器已断开')
            buffer.extend(chunk)
            if len(buffer) > 4096:
                raise OSError('错误队列应答过长')
        text = buffer.decode('ascii', errors='backslashreplace').rstrip('\r\n')
        event['ms'] = round((monotonic() - start) * 1000.0, 3)
        event['reply'] = text[:200]
        match = _ERROR_LINE.fullmatch(text)
        if not match or b'\n' in buffer[:-1]:
            raise OSError('错误队列应答格式异常')
        if int(match.group(1)) == 0:
            return errors
        errors.append(text[:200])
    raise OSError('CMP180 错误队列未清空')


def _error_codes(errors) -> list:
    codes = []
    for text in errors:
        match = _ERROR_LINE.fullmatch(text)
        if match:
            codes.append(int(match.group(1)))
    return codes


def _extra(radio, kind: str, command: str, seconds: float, limit: int, reserve: float = 0.0):
    """One extra read with the bookkeeping that switches it off when the instrument does not serve it.

    Returns (reply or None, note, info).  note 'read' is the only one that lets the reply count for the ID.
    info: {'ms', 'state', 'errors'} of this read (empty when the read is switched off or skipped).
    reserve: with a hard time budget, the seconds that must stay free for the rest of the port measurement."""
    if not _shared.enabled[kind]:
        return None, 'off', {}
    if not _shared.ever_worked[kind]:
        seconds = max(seconds, FIRST_SECONDS)
    else:
        seconds = min(max(seconds, FIRST_SECONDS), max(seconds, 2.5 * _shared.slowest[kind]))
    if _hard(radio):
        available = radio._deadline - monotonic() - reserve
        if available < HARD_MIN_SECONDS:
            return None, 'no_time', {}          # not asked: nothing was sent, nothing counts as a failure
        seconds = min(seconds, available)
    started = monotonic()
    _shared.asked[kind] += 1
    try:
        reply, errors, state = _ask(radio, command, seconds, limit)
    except ExtraReadFault as exc:            # this batch ends here; the next one runs without this read
        _shared.failures[kind] = MAX_FAILURES
        _shared.enabled[kind] = False
        _shared.disabled_reason[kind] = str(exc)[:160]
        _shared.off_because[kind] = 'fault'
        raise
    info = {'ms': round((monotonic() - started) * 1000.0, 1), 'state': state}
    if errors:
        info['errors'] = errors[:4]
    if state == 'answered':                  # a prompt answer costs no time: never a reason to switch off
        _shared.failures[kind] = 0
        if reply is None:
            return None, 'unreadable', info
        _shared.answered[kind] += 1
        _shared.ever_worked[kind] = True
        _shared.slowest[kind] = max(_shared.slowest[kind], monotonic() - started)
        _shared.off_because.pop(kind, None)              # it is back after having been switched off
        _shared.disabled_reason.pop(kind, None)
        return reply, ('error: ' + errors[0])[:160] if errors else 'read', info
    # no reply within the time allowed
    _shared.failures[kind] += 1
    note = ('error: ' + errors[0]) if errors else 'no_reply'
    unknown = not _shared.ever_worked[kind] and any(-199 <= code <= -100 for code in _error_codes(errors))
    if unknown:                              # a command error and never an answer: the instrument does not know it
        _shared.enabled[kind] = False
        _shared.disabled_reason[kind] = note[:160]
        _shared.off_because[kind] = 'unsupported'
    elif _shared.failures[kind] >= MAX_FAILURES:
        _shared.enabled[kind] = False
        _shared.disabled_reason[kind] = note[:160]
        _shared.off_because[kind] = 'no_reply'
        _shared.retry_at[kind] = monotonic() + RETRY_SECONDS
    if state == 'late' and reply is not None and not errors:
        return reply, 'read', info           # complete after all: use it, it still counts towards switching off
    return None, note[:160], info


# ------------------------------------------------------------------------------------------ trace decoding
def decode_trace_reply(reply: str, channel: int, seconds: float = DECODE_SECONDS):
    """Trace reply -> (decoder result, values).  Tries the sampling rate that worked last, then 4, then the rest.

    seconds: once this much time is spent, no further sampling rate is tried."""
    reliability, values = fdev.parse_trace_reply(reply)
    order = []
    if _shared.samples_per_symbol:
        order.append(_shared.samples_per_symbol)
    if 4 not in order:
        order.append(4)
    if _shared.full_searches < FULL_SEARCHES:
        order += [n for n in SAMPLES_PER_SYMBOL if n not in order]
    result, started, tried = {}, monotonic(), 0
    for sps in order:
        result = fdev.decode_trace(values, channel, sps)
        tried += 1
        if result.get('crc_ok'):
            _shared.samples_per_symbol = sps
            break
        if monotonic() - started > seconds:               # a very long trace: do not hold the measurement up
            break
    else:
        if len(order) > 2:
            _shared.full_searches += 1
    result['rates_tried'] = tried
    result['decode_ms'] = round((monotonic() - started) * 1000.0, 1)
    result['trace_reliability'] = reliability
    result['points'] = len(values)
    return result, values


def pack_text(text: str) -> str:
    """Exact reply text -> base64(zlib(ascii))."""
    return base64.b64encode(zlib.compress(text.encode('ascii', errors='replace'), 6)).decode('ascii')


def unpack_text(text: str) -> str:
    """Inverse of pack_text (for offline analysis of report.json)."""
    return zlib.decompress(base64.b64decode(text)).decode('ascii')


def _store_trace(radio, channel, reply, values, decoded, agrees, info) -> int:
    """Append one record to result['fdev'] and return its index.  Every trace reply gets a record."""
    records = radio._partial.setdefault('fdev', [])
    not_numbers = sum(1 for v in values if v != v)
    record = {
        'channel': channel,
        'characters': len(reply),
        'points': len(values),
        'not_numbers': not_numbers,
        'reliability': decoded.get('trace_reliability'),
        'ms': info.get('ms'),
        'state': info.get('state'),
        'sha256_16': hashlib.sha256(reply.encode('ascii', errors='replace')).hexdigest()[:16],
        'head': reply[:120],
        'tail': reply[-60:],
        'decode': {key: decoded.get(key) for key in (
            'ok', 'crc_ok', 'reason', 'samples_per_symbol', 'sample_phase', 'start_symbol', 'inverted', 'correlation',
            'carrier_offset_hz', 'deviation_hz', 'eye_margin', 'pdu_type_name', 'length', 'header_hex', 'payload_hex',
            'rates_tried', 'decode_ms')},
    }
    if info.get('errors'):
        record['errors'] = info['errors']
    # The samples are kept for a limited number of traces.  The exact text is kept instead for the first traces
    # of a run and for every trace the decoder did not understand, so that it can be studied as the instrument sent it.
    blobs = ('int16_100hz_zlib_b64', 'reply_zlib_b64')
    stored = sum(len(r.get(key, '')) for r in records for key in blobs)
    with_text = sum(1 for r in records if 'reply_zlib_b64' in r)
    with_data = sum(1 for r in records if any(key in r for key in blobs))
    odd = not decoded.get('crc_ok') or not_numbers or bool(info.get('errors'))
    key = blob = None
    if _shared.raw_stored < RAW_FIRST or (odd and with_text < KEEP_RAW):
        key, blob = 'reply_zlib_b64', pack_text(reply)
    elif with_data < KEEP_TRACES or (not agrees and with_data < KEEP_TRACES_ODD):
        key, blob = 'int16_100hz_zlib_b64', pack_trace(values)
    if blob is not None:
        if stored + len(blob) <= STORE_BUDGET:
            record[key] = blob
            if key == 'reply_zlib_b64':
                _shared.raw_stored += 1
        else:
            record['data_not_stored'] = '超出单口波形存储上限'
    records.append(_clean(record))
    return len(records) - 1


def _store_unread(radio, channel, reply, info, reason):
    """Record of a trace reply that could not be examined at all.  Never raises; returns the index or None."""
    try:
        records = radio._partial.setdefault('fdev', [])
        record = {'channel': channel, 'characters': len(reply), 'ms': info.get('ms'), 'state': info.get('state'),
                  'sha256_16': hashlib.sha256(reply.encode('ascii', errors='replace')).hexdigest()[:16],
                  'head': reply[:120], 'tail': reply[-60:], 'decode': {'ok': False, 'crc_ok': False, 'reason': reason}}
        stored = sum(len(r.get(key, '')) for r in records for key in ('int16_100hz_zlib_b64', 'reply_zlib_b64'))
        blob = pack_text(reply)
        if stored + len(blob) <= STORE_BUDGET:
            record['reply_zlib_b64'] = blob
        records.append(_clean(record))
        return len(records) - 1
    except Exception:
        return None


# ------------------------------------------------------------------------------------------------ capture
def parse_payload(text):
    """DPAYload parser for the driver's read table.  Outside capture() below it is the strict parser."""
    if getattr(_capture_state, 'active', False) and isinstance(text, str):
        match = _NOTHING_DECODED.fullmatch(text.strip())
        if match:
            _capture_state.unavailable = text.strip()[:60]
            text = '%s,%s' % (match.group(1), match.group(2))      # the two-field form the parser knows as "empty"
    return _strict_parse_payload(text)


def capture(self, channel, attempt):
    """One capture: the driver's three reads (self._capture_scalar), then the check against the trace."""
    _capture_state.active, _capture_state.unavailable = True, None
    failure = None
    try:
        try:
            self._capture_scalar(channel, attempt)
        except MissedBurst as exc:
            failure = exc
    finally:
        _capture_state.active = False
    raw = attempt.get('raw')
    captured = (isinstance(raw, dict) and 'dpayload' in raw and _first_field(raw.get('pvtime')) in ('0', '+0')
                and (failure is None or failure.reliability == 0))
    if not captured:                      # no burst, or a temperature / reference case: nothing to add
        if failure is not None:
            raise failure
        return
    started = monotonic()
    try:
        failure = _cross_check(self, channel, attempt, raw, failure)
    finally:
        if not _hard(self):
            self._deadline += monotonic() - started      # the extra reads do not eat the port's time budget
    if failure is not None:
        raise failure


def _cross_check(radio, channel, attempt, raw, failure):
    """Compare DPAYload with the packet in the capture itself.  Returns the exception to raise, or None."""
    claimed = instrument_payload(raw.get('dpayload'))
    note = {'source': 'dpayload' if failure is None else None,
            'dpayload': 'read' if claimed is not None else 'empty'}
    if getattr(_capture_state, 'unavailable', None):
        note['dpayload_reply'] = _capture_state.unavailable
    packet = None
    with_address = _id_only(radio)
    if _shared.enabled['trace'] or (with_address and _shared.enabled['address']):
        # The driver checks the instrument's error queue right after a capture.  Do that check first, in the
        # driver's own way, so that an error left by the capture itself is reported exactly as before and
        # is not mistaken for (or swallowed with) an error of the extra reads.
        radio._check_errors()
    reserve = HARD_MARGIN_SECONDS + HARD_CHANNEL_SECONDS * sum(1 for number in FREQUENCIES if number > channel)
    reply, state, info = _extra(radio, 'trace', TRACE_QUERY, TRACE_SECONDS, TRACE_LIMIT, reserve)
    if reply is None:
        note['trace'] = state
    else:
        try:
            if _hard(radio):                          # decoding has to fit into the time window as well
                decoded, values = decode_trace_reply(
                    reply, channel, min(DECODE_SECONDS, max(0.0, radio._deadline - monotonic() - reserve)))
            else:
                decoded, values = decode_trace_reply(reply, channel)
            if state != 'read':                       # it came with an entry in the error queue: record it, do not use it
                note['trace'] = state
            elif decoded.get('crc_ok'):
                packet = bytes.fromhex(decoded['payload_hex'])
                note['trace'] = 'match' if packet == claimed else 'crc_ok'
            else:
                note['trace'] = 'no_packet'
                note['trace_reason'] = str(decoded.get('reason') or '')[:80]
            note['fdev'] = _store_trace(radio, channel, reply, values, decoded,
                                        agrees=packet is not None and packet == claimed, info=info)
        except Exception as exc:                      # a reply the decoder cannot cope with must never stop the measurement
            packet = None
            note['trace'] = 'decoder_error'
            note['trace_reason'] = ('%s: %s' % (type(exc).__name__, exc))[:80]
            index = _store_unread(radio, channel, reply, info, note['trace_reason'])
            if index is not None:
                note['fdev'] = index
    if info.get('ms') is not None:
        note['trace_ms'] = info['ms']
    if with_address:
        address, state, info = _extra(radio, 'address', ADDRESS_QUERY, ADDRESS_SECONDS, 4096)
        if address is not None and state == 'read':
            raw['adv_address'] = address
        elif state != 'off':
            note['adv_address'] = state
    if packet is not None and packet != claimed:
        # The capture holds a CRC-checked packet and DPAYload shows something else (or nothing).
        note['dpayload'] = 'differs' if claimed is not None else note['dpayload']
        if claimed is not None:
            note['dpayload_hex'] = claimed.hex()
        try:
            fields = _strict_parse_payload(as_dpayload_text(packet))   # the program's own rules for ID and MAC
        except MissedBurst as exc:                                     # a real packet, but not a CCL tag broadcast
            for key in ('corrected_hex', 'mac_address'):
                attempt.pop(key, None)
            attempt['tag_id'] = ''
            note['source'] = None
            attempt['id_check'] = _clean(note)
            return exc
        attempt.update(fields)
        note['source'] = 'trace'
        if failure is not None:
            judge(attempt, radio.limits)                               # the original stopped before judging
        failure = None
    attempt['id_check'] = _clean(note)
    return failure


# ------------------------------------------------------------------------------------------------ measure
def _rearm():
    """Give a query that was switched off for not answering one more try (see "Fail-safe" in the module text).

    A try that gets no reply costs its full waiting time, so there is at most one per RETRY_SECONDS."""
    now = monotonic()
    for kind in ('trace', 'address'):
        if _shared.enabled[kind] or _shared.off_because.get(kind) != 'no_reply' or now < _shared.retry_at[kind]:
            continue
        if not _shared.ever_worked[kind]:
            if _shared.reprobes[kind] >= REPROBES_NEVER_WORKED:
                continue
            _shared.reprobes[kind] += 1
        _shared.enabled[kind] = True
        _shared.failures[kind] = MAX_FAILURES - 1          # one more missing reply switches it off again
        _shared.retry_at[kind] = now + RETRY_SECONDS


def before_measure():
    """Called by CMP180.measure before a port measurement."""
    _rearm()


def after_measure(result):
    """Called by CMP180.measure with the finished result of a port measurement.  Never raises."""
    if isinstance(result, dict):
        try:
            _review(result)
        except Exception as exc:                                       # never lose a finished measurement
            result['id_guard'] = {'error': '%s: %s' % (type(exc).__name__, str(exc)[:200])}
    return result


def _captures(rows):
    for row in rows:
        history = row.get('history')
        for attempt in history if isinstance(history, list) else ():
            if isinstance(attempt, dict):
                yield row, attempt


def _tag_payload(reading):
    """The 26 payload bytes (hex) of a reading that carries a tag ID, else None."""
    text = reading.get('corrected_hex')
    if reading.get('tag_id') and isinstance(text, str) and len(text) == 2 * TAG_PAYLOAD_BYTES:
        return text.lower()
    return None


def _review(result):
    """Rule 2: a payload counts once.  Withdraw IDs read from repeated payloads and decide again."""
    rows = result.get('channels')
    if not isinstance(rows, list):
        return
    now = monotonic()
    with _shared.lock:
        _shared.measurements += 1
        number = _shared.measurements
        for key in [k for k, (t, _) in _shared.seen.items() if now - t > MEMORY_SECONDS]:
            del _shared.seen[key]
        counts = Counter(p for p in (_tag_payload(a) for _, a in _captures(rows)) if p)
        on_air = {}                                   # payload -> channels whose trace held it with a correct CRC
        for row, attempt in _captures(rows):
            payload, check = _tag_payload(attempt), attempt.get('id_check')
            if payload and isinstance(check, dict) and check.get('trace') in ('match', 'crc_ok'):
                on_air.setdefault(payload, set()).add(row.get('channel'))
        stale = {}
        for payload, count in counts.items():
            if len(on_air.get(payload, ())) >= 2:
                continue                              # received twice from the air: fresh by construction
            if payload in _shared.seen:
                stale[payload] = 'seen_before'
            elif count > 1:
                stale[payload] = 'repeated'
        for payload in counts:
            _shared.seen[payload] = (now, number)
            _shared.seen.move_to_end(payload)
        while len(_shared.seen) > MEMORY_ENTRIES:
            _shared.seen.popitem(last=False)
    withdrawn = {}
    readings = [a for _, a in _captures(rows)] + [row for row in rows if isinstance(row, dict)]
    for reading in readings:
        payload = _tag_payload(reading)
        if payload in stale:
            withdrawn.setdefault(reading['tag_id'], stale[payload])
            reading.update(stale_tag_id=reading['tag_id'], tag_id='', stale=stale[payload])
            if 'mac_address' in reading:                  # the address belongs to the old broadcast as well
                reading['stale_mac_address'] = reading.pop('mac_address')
    checks = [a.get('id_check') for _, a in _captures(rows) if isinstance(a.get('id_check'), dict)]
    selected = [row.get('id_check') for row in rows if isinstance(row, dict) and isinstance(row.get('id_check'), dict)]
    guard = {
        'stale': bool(withdrawn),
        'withdrawn': withdrawn,
        'captures_checked': len(checks),
        'trace_read': sum(1 for c in checks if 'fdev' in c),
        'trace_results': dict(Counter(str(c.get('trace'))[:40] for c in checks)),
        'trace_crc_ok': sum(1 for c in checks if c.get('trace') in ('match', 'crc_ok')),
        'dpayload_differs': sum(1 for c in checks if c.get('dpayload') == 'differs'),
        'from_trace': sum(1 for c in selected if c.get('source') == 'trace'),
        'trace_enabled': _shared.enabled['trace'],
    }
    if not _shared.enabled['trace']:
        guard['trace_off_reason'] = _shared.disabled_reason.get('trace', '')
    if withdrawn:
        channels = [row.get('channel') for row in rows]
        if channels == list(FREQUENCIES):
            result.update(decide(rows))
        else:
            result.update(tag_id='', confirmed_count=0)
        result['reason'] = '%s；%s' % (result.get('reason') or '', STALE_RESULT_NOTE)
        guard['note'] = STALE_SLOT_REASON
    else:
        guard['note'] = _slot_note(guard, selected)
    result['id_guard'] = _clean(guard)


def _slot_note(guard, selected) -> str:
    if any(c.get('source') == 'trace' and c.get('dpayload') == 'differs' for c in selected):
        return NOTE_TRACE_USED
    if any(c.get('source') == 'trace' for c in selected):
        return NOTE_TRACE_FILLED
    matched = sum(1 for c in selected if c.get('source') == 'dpayload' and c.get('trace') == 'match')
    if matched:
        return NOTE_TRACE_MATCH % matched
    if any(c.get('trace') in ('match', 'crc_ok') for c in selected):
        return NOTE_OTHER_DEVICE
    if not guard['captures_checked']:
        return ''
    return NOTE_TRACE_FAILED if guard['trace_read'] else NOTE_TRACE_OFF


# ------------------------------------------------------------------------------------- reading a report back
def trace_evidence(attempt):
    """How the trace check bears on the duplicate evidence of one reading (used by ccl/m1_rf_evidence.py).

    Returns None when the reading was not corrected (judge it by DPAYload as before), otherwise the list of
    byte strings that count as its evidence: the corrected payload and its address, or nothing when DPAYload
    is known to be wrong for this capture and there is no trustworthy replacement."""
    check = attempt.get('id_check') if isinstance(attempt, dict) else None
    if not isinstance(check, dict) or not (check.get('source') == 'trace' or check.get('dpayload') == 'differs'):
        return None
    if check.get('source') == 'trace' and attempt.get('reliability') == 0 and not attempt.get('power_unavailable'):
        try:
            data = bytes.fromhex(attempt.get('corrected_hex') or '')
        except (TypeError, ValueError):
            return []
        if len(data) == TAG_PAYLOAD_BYTES:
            return [data, data[:6]]
    return []


def stored_packet(result, reading):
    """Decode again the trace that report.json kept for one reading and return its payload bytes.

    result: the port measurement (event["rf"]); reading: one of its channels (or attempts) whose ID came from
    the trace.  Raises ValueError when the report does not hold that trace or it no longer decodes."""
    check = reading.get('id_check') if isinstance(reading, dict) else None
    records = result.get('fdev') if isinstance(result, dict) else None
    index = check.get('fdev') if isinstance(check, dict) else None
    if (type(index) is not int or not isinstance(records, list) or not 0 <= index < len(records)
            or not isinstance(records[index], dict)):
        raise ValueError('报告缺少该频道的波形记录')
    record, channel = records[index], reading.get('channel')
    if type(channel) is not int or channel not in FREQUENCIES or record.get('channel') != channel:
        raise ValueError('波形记录与频道不符')
    try:
        if isinstance(record.get('reply_zlib_b64'), str):
            _, values = fdev.parse_trace_reply(unpack_text(record['reply_zlib_b64']))
        elif isinstance(record.get('int16_100hz_zlib_b64'), str):
            values = unpack_trace(record['int16_100hz_zlib_b64'])
        else:
            raise ValueError('报告未保存该频道的波形数据')
    except (TypeError, zlib.error, struct.error, UnicodeError, binascii.Error) as exc:
        raise ValueError('波形记录已损坏') from exc
    if len(values) > TRACE_LIMIT:
        raise ValueError('波形记录过长')
    decode = record.get('decode')
    rate = decode.get('samples_per_symbol') if isinstance(decode, dict) else None
    order = ([rate] if type(rate) is int and rate in SAMPLES_PER_SYMBOL else []) + [4]
    for sps in dict.fromkeys(order):
        decoded = fdev.decode_trace(values, channel, sps)
        if decoded.get('crc_ok'):
            return bytes.fromhex(decoded['payload_hex'])
    raise ValueError('保存的波形未通过 CRC')


def reset():
    """Forget what this process has learned: which queries work, how fast they are, the payloads seen.

    For tests.  The program never calls it; restarting the program has the same effect."""
    global _shared
    _shared = _Shared()


def status() -> dict:
    return {'enabled': dict(_shared.enabled), 'failures': dict(_shared.failures),
            'asked': dict(_shared.asked), 'answered': dict(_shared.answered),
            'slowest_s': {kind: round(value, 3) for kind, value in _shared.slowest.items()},
            'ever_worked': dict(_shared.ever_worked), 'off_because': dict(_shared.off_because),
            'disabled_reason': dict(_shared.disabled_reason), 'samples_per_symbol': _shared.samples_per_symbol,
            'remembered_payloads': len(_shared.seen)}
