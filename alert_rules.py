"""Shared closing-bar MA rules. No market, network or clock dependencies."""
from math import isfinite

VOLUME_PERIOD = 20
TREND_PERIODS = (20, 60, 120)


def minimum_bars(e):
    if e.get("strategy") == "macd":
        return int(e.get("macd_slow", 26)) + int(e.get("macd_signal", 9)) + 1
    if e.get("strategy") == "bb":
        return int(e.get("bb_period", 20)) + 1
    if e.get("ma_unit") == "price":
        return 2
    if e.get("ma_long_period"):
        return int(e["ma_long_period"]) + 1
    extra = 1 if e.get("confirm_bar") else 0
    needed = int(e.get("ma_period", 20)) + 1 + extra
    if e.get("volume_only"):
        needed = max(needed, VOLUME_PERIOD + 1 + extra)
    return needed


def number(value):
    return f"{float(value):,.8f}".rstrip("0").rstrip(".")


def trend(close):
    if len(close) < TREND_PERIODS[-1]:
        return "이력 부족"
    a, b, c = (close.iloc[-p:].mean() for p in TREND_PERIODS)
    return "정배열" if a > b > c else "역배열" if a < b < c else "혼조"


def volume_ratio(volume, i):
    if i < VOLUME_PERIOD:
        return None
    baseline = volume.iloc[i - VOLUME_PERIOD:i].mean()
    v = volume.iloc[i]
    if not (isfinite(baseline) and baseline > 0 and isfinite(v)):
        return None
    return v / baseline


def ma_event(e, frame):
    """Emit only the latest closed bar's event. Confirmation uses the breakout's volume."""
    p = int(e.get("ma_period", 20))
    n = len(frame)
    if p < 2 or n < p + 1:
        return None
    close = frame["close"]
    ma = close.rolling(p).mean()
    delta = close - ma
    latest = n - 1
    confirm = bool(e.get("confirm_bar"))
    i = latest - int(confirm)
    side = 0
    if i >= p:
        prev, now = delta.iloc[i - 1], delta.iloc[i]
        if prev < 0 <= now:
            side = 1
        elif prev > 0 >= now:
            side = -1
    if side and (not confirm or delta.iloc[-1] * side >= 0):
        signal = "🟢 상향 돌파" if side > 0 else "🔴 하향 이탈"
        if confirm:
            signal += " · 다음 봉 확인"
    else:
        near = float(e.get("near_pct", 0))
        if not 0 < near <= 10 or min(ma.iloc[-2], ma.iloc[-1]) <= 0:
            return None
        before, after = delta.iloc[-2] / ma.iloc[-2], delta.iloc[-1] / ma.iloc[-1]
        # One entry into the band on the same side. Do not double-report a breakout.
        if not (before * after > 0 and abs(before) > near / 100 >= abs(after)):
            return None
        i = latest
        signal = f"🔔 근접 ({after:+.2%})"
    ratio = volume_ratio(frame["volume"], i)
    if e.get("volume_only") and (ratio is None or ratio < 1.5):
        return None
    tag = "돌파·이탈 봉 거래량" if i != latest else "거래량"
    volume = f"{tag} {ratio:.2f}배" if ratio is not None else "거래량 비교 불가"
    if ratio is not None and ratio >= 1.5:
        volume = "🔥 " + volume
    return f"{signal} · 이평선 {p} ({number(ma.iloc[-1])}) · {volume}"


def ma_messages(events, title, footer=""):
    """One asset, unit and closing time per call. Keep separately requested messages apart."""
    groups = {}
    for idx, (entry, line, alignment) in enumerate(events):
        key = (None if entry.get("merge_ma", True) else idx, entry.get("show_trend", True))
        lines = groups.setdefault(key, ([], alignment))[0]
        if line not in lines:
            lines.append(line)
    for (_, show), (lines, alignment) in groups.items():
        tail = (f"\n배열(20·60·120) {alignment}" if show else "") + footer
        parts = []
        for line in lines:
            if parts and len(title + "\n".join(parts + [line]) + tail) > 3700:
                yield title + "\n".join(parts) + tail
                parts = []
            parts.append(line)
        if parts:
            yield title + "\n".join(parts) + tail
