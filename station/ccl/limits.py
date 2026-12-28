"""Plain wording for a reading that is outside its limits.

A reject reason is read by the customer, who should not have to open the settings to learn
whether the value was too high or too low. The limits in force at the time are written into
the reason, so a later change of settings does not rewrite what an old record says.
"""

SEPARATOR = "；"


def _digits(gap, digits):
    """Enough decimals for a small distance to show, so a reject never reads as "0.00 beyond the limit"."""
    while gap and digits < 6 and round(gap, digits) == 0:
        digits += 1
    return digits


def outside(name, value, low, high, unit, *, digits=2, open_high=False, symbol="", words=("偏低", "偏高")):
    """One sentence: which way, the reading, the allowed range and the distance from the limit."""
    below = value < low
    gap = low - value if below else value - high
    digits = _digits(gap, digits)
    if open_high:
        span = f"{low:.{digits}f} ≤ {symbol or name} < {high:.{digits}f} {unit}"
    else:
        span = f"{low:.{digits}f} 至 {high:.{digits}f} {unit}"
    if below:
        distance = f"低于下限 {gap:.{digits}f} {unit}"
    elif open_high and round(gap, digits) == 0:
        distance = "等于上限，上限本身不合格"
    else:
        distance = f"高于上限 {gap:.{digits}f} {unit}"
    return f"{name}{words[0] if below else words[1]}：实测 {value:.{digits}f} {unit}，允许 {span}，{distance}"


def above(name, value, high, unit, *, digits=2):
    """For a reading that only has an upper limit."""
    digits = _digits(value - high, digits)
    return f"{name}偏高：实测 {value:.{digits}f} {unit}，上限 {high:.{digits}f} {unit}，高出 {value - high:.{digits}f} {unit}"


def short(reason):
    """The few words shown in a slot tile: the first reason, without its numbers."""
    first = str(reason or "").split(SEPARATOR)[0].split("：")[0].split("，")[0].strip()
    return first if len(first) <= 16 else first[:15] + "…"
