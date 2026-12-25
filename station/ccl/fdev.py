"""Read a Bluetooth LE advertising packet out of an R&S frequency-deviation trace.

Part of CCL-Field since v0.4.18 (used by ccl/id_reader.py).  No I/O, standard library only.

Why: the CMP180 result "DPAYload" (advertising payload) stops refreshing after an RF2.x port has been
used.  The frequency-deviation trace is a documented result that is calculated from the capture
itself, so the packet can be recovered from it without DPAYload - and its CRC can be checked.

Input : reply of   FETCh:BLUetooth:MEAS<i>:MEValuation:TRACe:FDEViation:CURRent?
        = <reliability>, <FDev_1>, ..., <FDev_m>   (Hz)
        LE 1M: 4 samples per symbol; the trace covers the whole burst plus 160 symbols before
        symbol 0 and 100 symbols after the last symbol (R&S CMW Bluetooth user manual, 7.2.5.5).
        The decoder does not rely on these numbers: it searches the trace for the preamble and
        access address, so a different lead-in length is fine.
Output: PDU type, payload bytes (for ADV_xxx: AdvA + AdvData - the same bytes DPAYload returns),
        and whether the packet's own CRC is correct.

Status: checked against simulated traces and offline replays of v0.4.19 ID-only captures.
        The test payloads here are synthetic. Field captures stay outside the repository.

Stand-alone use:   python fdev.py --self-test
                   python fdev.py --channel 37 reply.txt
"""
from __future__ import annotations

import json
import math
import sys

ADV_ACCESS_ADDRESS = 0x8E89BED6
CRC_INIT_ADV = 0x555555
CHANNEL_OF_MHZ = {2402: 37, 2426: 38, 2480: 39}
PDU_TYPES = {0: 'ADV_IND', 1: 'ADV_DIRECT_IND', 2: 'ADV_NONCONN_IND', 3: 'SCAN_REQ', 4: 'SCAN_RSP',
             5: 'CONNECT_IND', 6: 'ADV_SCAN_IND', 7: 'ADV_EXT_IND'}


# ----------------------------------------------------------------------------- bit helpers
def bits_lsb_first(data: bytes) -> list[int]:
    return [(byte >> i) & 1 for byte in data for i in range(8)]


def bytes_lsb_first(bits) -> bytes:
    bits = list(bits)
    return bytes(sum(bit << i for i, bit in enumerate(bits[p:p + 8])) for p in range(0, len(bits) - 7, 8))


def whitening_bits(channel_index: int, count: int) -> list[int]:
    """LE data whitening, LFSR x^7 + x^4 + 1.  Position 0 = 1, positions 1..6 = channel index, MSB first."""
    reg = [1] + [(channel_index >> (5 - i)) & 1 for i in range(6)]
    out = []
    for _ in range(count):
        bit = reg[6]
        out.append(bit)
        reg = [bit, reg[0], reg[1], reg[2], reg[3] ^ bit, reg[4], reg[5]]
    return out


def crc24_bits(pdu: bytes, init: int = CRC_INIT_ADV) -> list[int]:
    """LE CRC (x^24 + x^10 + x^9 + x^6 + x^4 + x^3 + x + 1) over the PDU; returned in transmission order."""
    lfsr = init
    for byte in pdu:
        for i in range(8):
            feedback = ((lfsr >> 23) & 1) ^ ((byte >> i) & 1)
            lfsr = (lfsr << 1) & 0xFFFFFF
            if feedback:
                lfsr ^= 0x00065B
    return [(lfsr >> (23 - k)) & 1 for k in range(24)]


def sync_bits(access_address: int = ADV_ACCESS_ADDRESS) -> list[int]:
    """Preamble + access address as they appear on air (40 bits)."""
    preamble = [0, 1] * 4 if access_address & 1 == 0 else [1, 0] * 4
    return preamble + bits_lsb_first(access_address.to_bytes(4, 'little'))


def air_bits(pdu: bytes, channel_index: int, access_address: int = ADV_ACCESS_ADDRESS) -> list[int]:
    """Complete packet as transmitted: preamble, access address, whitened PDU + CRC."""
    body = bits_lsb_first(pdu) + crc24_bits(pdu)
    return sync_bits(access_address) + [b ^ w for b, w in zip(body, whitening_bits(channel_index, len(body)))]


# ----------------------------------------------------------------------------- SCPI replies
def parse_trace_reply(reply: str) -> tuple[int | None, list[float]]:
    """'<reliability>,<v1>,<v2>,...'  ->  (reliability, values).  NAV / INV / NCAP become NaN."""
    parts = [p.strip() for p in reply.strip().split(',')]
    if not parts or parts == ['']:
        return None, []
    try:
        reliability = int(float(parts[0]))
    except ValueError:
        reliability = None
    values = []
    for part in parts[1:]:
        try:
            values.append(float(part))
        except ValueError:
            values.append(math.nan)
    return reliability, values


def payload_from_dpayload_reply(reply: str) -> bytes | None:
    """'0,26,"01001001",...' (bit strings, first transmitted bit first)  ->  payload bytes."""
    parts = [p.strip() for p in reply.strip().split(',')]
    if len(parts) < 3 or not parts[2].startswith('"'):
        return None
    return bytes(int(p.strip('"')[::-1], 2) for p in parts[2:] if p.strip('"'))


# ----------------------------------------------------------------------------- decoder
def decode_trace(values, channel_index: int, samples_per_symbol: int | None = 4,
                 access_address: int = ADV_ACCESS_ADDRESS, min_correlation: float = 0.5,
                 max_candidates: int = 16) -> dict:
    """Recover the advertising-channel packet from frequency-deviation samples (Hz).

    samples_per_symbol: 4 for LE 1M according to the manual; None tries 4, 8, 2, 16, 1 in turn.
    Returns a dict.  result['crc_ok'] is the only thing that makes the bytes trustworthy.
    """
    if samples_per_symbol is None:
        result = {}
        for sps in (4, 8, 2, 16, 1):
            result = decode_trace(values, channel_index, sps, access_address, min_correlation, max_candidates)
            if result['crc_ok']:
                break
        return result
    sps = samples_per_symbol
    x = [0.0 if (v is None or v != v) else float(v) for v in values]
    result = {'ok': False, 'crc_ok': False, 'reason': '', 'samples': len(x), 'channel_index': channel_index,
              'samples_per_symbol': sps}
    pattern = sync_bits(access_address)
    if len(x) < (len(pattern) + 16 + 24) * sps:
        result['reason'] = 'trace too short (%d samples)' % len(x)
        return result
    # light smoothing over about half a symbol - lowers the noise without closing the eye
    half = sps // 4
    if half:
        weights = [half + 1 - abs(i) for i in range(-half, half + 1)]
        scale = 1.0 / sum(weights)
        y = list(x)
        for i in range(half, len(x) - half):
            y[i] = scale * sum(w * x[i - half + j] for j, w in enumerate(weights))
    else:
        y = x
    mean_p = sum(pattern) / len(pattern)
    ref = [b - mean_p for b in pattern]
    ref_energy = sum(r * r for r in ref)
    candidates = []
    for phase in range(sps):
        s = y[phase::sps]
        for k in range(0, len(s) - len(pattern) - 40 + 1):
            window = s[k:k + len(pattern)]
            mean_w = sum(window) / len(window)
            energy = sum((w - mean_w) ** 2 for w in window)
            if energy <= 0.0:
                continue
            corr = sum(r * w for r, w in zip(ref, window)) / math.sqrt(ref_energy * energy)
            if abs(corr) >= min_correlation:
                candidates.append((abs(corr), corr, phase, k))
    if not candidates:
        result['reason'] = 'no preamble/access address found'
        return result
    candidates.sort(reverse=True)
    best_fail = None
    for _, corr, phase, k in candidates[:max_candidates]:
        attempt = _decode_at(y[phase::sps], k, pattern, channel_index, inverted=corr < 0)
        attempt.update(correlation=round(abs(corr), 3), sample_phase=phase, start_symbol=k,
                       start_sample=k * sps + phase, inverted=corr < 0)
        if attempt['crc_ok']:
            result.update(attempt, ok=True, reason='')
            return result
        if best_fail is None:
            best_fail = attempt
    result.update(best_fail or {})
    result['ok'] = False
    result['reason'] = result.get('reason') or 'CRC mismatch'
    return result


def _decode_at(s, k, pattern, channel_index, inverted):
    sign = -1.0 if inverted else 1.0
    window = [sign * v for v in s[k:k + len(pattern)]]
    ones = [w for w, b in zip(window, pattern) if b]
    zeros = [w for w, b in zip(window, pattern) if not b]
    m1, m0 = sum(ones) / len(ones), sum(zeros) / len(zeros)
    dc, dev = (m1 + m0) / 2.0, (m1 - m0) / 2.0
    out = {'crc_ok': False, 'carrier_offset_hz': round(sign * dc, 1), 'deviation_hz': round(dev, 1)}
    if dev <= 0:
        out['reason'] = 'no deviation'
        return out
    raw, margins = [], []
    for v in s[k + len(pattern):]:
        d = sign * v - dc
        bit = 1 if d > 0 else 0
        raw.append(bit)
        margins.append(abs(d) / dev)
        error = d - (dev if bit else -dev)                      # decision-directed tracking of slow drift
        dc += 0.02 * max(-0.5 * dev, min(0.5 * dev, error))
    if len(raw) < 16 + 24:
        out['reason'] = 'packet runs past the end of the trace'
        return out
    white = whitening_bits(channel_index, len(raw))
    bits = [b ^ w for b, w in zip(raw, white)]
    header = bytes_lsb_first(bits[:16])
    length = header[1]
    total = 16 + 8 * length + 24
    out.update(pdu_type=header[0] & 0x0F, pdu_type_name=PDU_TYPES.get(header[0] & 0x0F, 'type %d' % (header[0] & 0x0F)),
               tx_add=(header[0] >> 6) & 1, rx_add=(header[0] >> 7) & 1, length=length)
    if total > len(bits):
        out['reason'] = 'length field %d does not fit the trace' % length
        return out
    pdu = bytes_lsb_first(bits[:16 + 8 * length])
    crc_ok = bits[16 + 8 * length:total] == crc24_bits(pdu)
    payload = pdu[2:]
    out.update(crc_ok=crc_ok, header_hex=header.hex(), payload_hex=payload.hex(),
               eye_margin=round(min(margins[:total]), 3), symbols=len(pattern) + total)
    if crc_ok and (header[0] & 0x0F) in (0, 2, 4, 6) and length >= 6:
        out['adv_address'] = ':'.join('%02x' % b for b in reversed(payload[:6]))
        out['adv_data_hex'] = payload[6:].hex()
    if not crc_ok:
        out['reason'] = 'CRC mismatch'
    return out


def decode_reply(reply: str, channel_index: int, **kwargs) -> dict:
    """Convenience: raw SCPI reply text -> result dict (adds the reliability value of the trace)."""
    reliability, values = parse_trace_reply(reply)
    result = decode_trace(values, channel_index, **kwargs)
    result['trace_reliability'] = reliability
    return result


def cross_check(dpayload_reply: str, trace_reply: str, channel_index: int, **kwargs) -> dict:
    """Compare what DPAYload says with what the capture itself contains.

    verdict:  'match'      - DPAYload equals the CRC-checked packet in the trace
              'stale'      - the trace holds a valid packet and DPAYload shows something else
              'unverified' - no CRC-checked packet could be read from the trace
    'payload_hex' in the returned dict is always the trace's packet when its CRC is correct.
    """
    decoded = decode_reply(trace_reply, channel_index, **kwargs)
    claimed = payload_from_dpayload_reply(dpayload_reply)
    if not decoded['crc_ok']:
        verdict = 'unverified'
    elif claimed is not None and claimed.hex() == decoded['payload_hex']:
        verdict = 'match'
    else:
        verdict = 'stale'
    decoded.update(verdict=verdict, dpayload_hex=claimed.hex() if claimed is not None else None)
    return decoded


# ----------------------------------------------------------------------------- signal model for tests
def simulate_trace(pdu: bytes, channel_index: int, rng, samples_per_symbol: int = 4, lead_symbols: int = 160,
                   tail_symbols: int = 100, offset_hz: float = 50e3, drift_hz: float = 20e3,
                   noise_hz: float = 15e3, deviation_hz: float = 250e3, bt: float = 0.5,
                   inverted: bool = False) -> list[float]:
    """GFSK frequency deviation as an analyzer would deliver it: noise, burst, noise."""
    oversample = 4
    hi = samples_per_symbol * oversample
    bits = air_bits(pdu, channel_index)
    nrz = []
    for b in [bits[0]] * 2 + bits + [bits[-1]] * 2:
        nrz += [1.0 if b else -1.0] * hi
    sigma = math.sqrt(math.log(2.0)) / (2.0 * math.pi * bt) * hi
    half = 2 * hi
    taps = [math.exp(-0.5 * (i / sigma) ** 2) for i in range(-half, half + 1)]
    norm = sum(taps)
    taps = [t / norm for t in taps]
    start = 2 * hi + rng.randrange(oversample)             # random sampling phase inside the symbol
    burst = []
    count = len(bits) * samples_per_symbol
    for i in range(count):
        centre = start + i * oversample
        acc = 0.0
        for j, t in enumerate(taps):
            acc += t * nrz[centre - half + j]
        value = deviation_hz * acc + offset_hz + drift_hz * i / count + rng.gauss(0.0, noise_hz)
        burst.append(-value if inverted else value)
    lead = [rng.uniform(-2e6, 2e6) for _ in range(lead_symbols * samples_per_symbol)]
    tail = [rng.uniform(-2e6, 2e6) for _ in range(tail_symbols * samples_per_symbol)]
    return lead + burst + tail


def make_pdu(payload: bytes, pdu_type: int = 2, tx_add: int = 1) -> bytes:
    return bytes([pdu_type | (tx_add << 6), len(payload)]) + payload


# Whitening sequence of advertising channel 37 as published in open BLE implementations (first 16 bytes).
_WHITENING_CH37 = bytes.fromhex('8dd257a13da766b0753111489677f8e3')
_TEST_PAYLOADS = [
    '01000000000213ffe0000f1a0ae5d4c3b2a10001000304050607',
    '02000000000213ffe0000f1a0ae6d4c3b2a10002001122334455',
    '03000000000213ffe0000f1a0ae7d4c3b2a1000300aabbccddee',
]


def self_test(verbose: bool = True) -> bool:
    import random
    rng = random.Random(20261224)
    ok = True

    def check(name, condition):
        nonlocal ok
        ok = ok and bool(condition)
        if verbose:
            print('  %-58s %s' % (name, 'ok' if condition else 'FAILED'))

    check('whitening sequence, channel 37', bytes_lsb_first(whitening_bits(37, 128)) == _WHITENING_CH37)
    check('CRC of a known packet', bytes_lsb_first(crc24_bits(bytes.fromhex('4206aabbccddeeff'))).hex() == _crc_reference('4206aabbccddeeff'))
    total = good = 0
    for hexpayload in _TEST_PAYLOADS:
        payload = bytes.fromhex(hexpayload)
        for channel in (37, 38, 39):
            for _ in range(4):
                trace = simulate_trace(make_pdu(payload), channel, rng, offset_hz=rng.uniform(-120e3, 120e3),
                                       drift_hz=rng.uniform(-50e3, 50e3), noise_hz=rng.choice([10e3, 25e3, 40e3]),
                                       lead_symbols=rng.choice([140, 160, 163]))
                r = decode_trace(trace, channel)
                total += 1
                good += r['crc_ok'] and r.get('payload_hex') == hexpayload
    check('synthetic payloads through a simulated trace (%d/%d)' % (good, total), good == total)
    trace = simulate_trace(make_pdu(bytes.fromhex(_TEST_PAYLOADS[0])), 37, rng)
    check('wrong channel index is rejected by the CRC', not decode_trace(trace, 38)['crc_ok'])
    check('inverted polarity is handled', decode_trace([-v for v in trace], 37)['crc_ok'])
    check('noise only gives no packet', not decode_trace([rng.uniform(-2e6, 2e6) for _ in range(2200)], 37)['crc_ok'])
    check('SCAN_REQ (12 bytes) decodes', decode_trace(simulate_trace(make_pdu(bytes.fromhex('010000000002020000000002'), 3), 37, rng), 37).get('payload_hex') == '010000000002020000000002')
    reply = '0,' + ','.join('%.6E' % v for v in trace)
    check('raw reply text', decode_reply(reply, 37)['crc_ok'])
    bits = ','.join('"%s"' % format(b, '08b')[::-1] for b in bytes.fromhex(_TEST_PAYLOADS[2]))
    check('DPAYload reply helper', payload_from_dpayload_reply('0,26,' + bits) == bytes.fromhex(_TEST_PAYLOADS[2]))
    check('cross-check flags an old DPAYload as stale', cross_check('0,26,' + bits, reply, 37)['verdict'] == 'stale')
    fresh = ','.join('"%s"' % format(b, '08b')[::-1] for b in bytes.fromhex(_TEST_PAYLOADS[0]))
    check('cross-check accepts a matching DPAYload', cross_check('0,26,' + fresh, reply, 37)['verdict'] == 'match')
    check('cross-check without a packet is unverified', cross_check('0,26,' + fresh, '6,NAV', 37)['verdict'] == 'unverified')
    for sps in (2, 8):
        other = simulate_trace(make_pdu(bytes.fromhex(_TEST_PAYLOADS[1])), 39, rng, samples_per_symbol=sps)
        found = decode_trace(other, 39, samples_per_symbol=None)
        check('other sampling rate found automatically (%d per symbol)' % sps, found['crc_ok'] and found['samples_per_symbol'] == sps)
    return ok


def _crc_reference(pdu_hex: str) -> str:
    """Independent bit-serial formulation of the same CRC (register shifted the other way round)."""
    state = [(CRC_INIT_ADV >> i) & 1 for i in range(24)]            # state[i] = position i
    for byte in bytes.fromhex(pdu_hex):
        for i in range(8):
            fb = state[23] ^ ((byte >> i) & 1)
            state = [fb] + state[:23]
            for tap in (1, 3, 4, 6, 9, 10):
                state[tap] ^= fb
    return bytes_lsb_first([state[23 - k] for k in range(24)]).hex()


def main(argv) -> int:
    if '--self-test' in argv:
        passed = self_test()
        print('self-test', 'passed' if passed else 'FAILED')
        return 0 if passed else 1
    if '--channel' not in argv or len(argv) < 4:
        print(__doc__)
        return 2
    channel = int(argv[argv.index('--channel') + 1])
    channel = CHANNEL_OF_MHZ.get(channel, channel)
    path = [a for a in argv[1:] if not a.startswith('--') and a != argv[argv.index('--channel') + 1]][-1]
    with open(path, encoding='utf-8', errors='replace') as handle:
        result = decode_reply(handle.read(), channel)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result['crc_ok'] else 1


if __name__ == '__main__':
    sys.exit(main(sys.argv))
