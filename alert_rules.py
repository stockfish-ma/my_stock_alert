"""Shared closing-bar MA rules. No market, network or clock dependencies."""
from math import isfinite, tanh
from dataclasses import dataclass
from html import escape

VOLUME_PERIOD = 20
RANK_WINDOW = 252
MIN_REFERENCE = 60
CHANGE_BARS = 5
TREND_HISTORY = 120 + RANK_WINDOW + CHANGE_BARS
TREND_PERIODS = (20, 60, 120)
# Each MA splits its budget equally between its two pairwise comparisons.
MA_WEIGHTS = {20: 14, 60: 10, 120: 6}
MA_PAIRS = ((20, 60), (20, 120), (60, 120))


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


def explain_signal(signal):
    """Short, factual explanations shared by the daily and intraday formatters."""
    if "MACD" in signal:
        return "MACD가 시그널선 위로 올라섰어요." if "골든" in signal else "MACD가 시그널선 아래로 내려갔어요."
    if "골든" in signal:
        return "단기 이평선이 장기 이평선 위로 올라섰어요."
    if "데드" in signal:
        return "단기 이평선이 장기 이평선 아래로 내려갔어요."
    if "상단" in signal:
        return "고가가 볼린저밴드 상단에 닿거나 그 위로 올랐어요."
    if "하단" in signal:
        return "저가가 볼린저밴드 하단에 닿거나 그 아래로 내렸어요."
    if "상향 도달" in signal:
        return "종가가 목표가 아래에서 목표가 이상으로 올랐어요."
    if "하향 도달" in signal:
        return "종가가 목표가 위에서 목표가 이하로 내렸어요."
    return ""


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
        signal = "상향 돌파" if side > 0 else "하향 이탈"
    else:
        near = float(e.get("near_pct", 0))
        if not 0 < near <= 10 or min(ma.iloc[-2], ma.iloc[-1]) <= 0:
            return None
        before, after = delta.iloc[-2] / ma.iloc[-2], delta.iloc[-1] / ma.iloc[-1]
        # One entry into the band on the same side. Do not double-report a breakout.
        if not (before * after > 0 and abs(before) > near / 100 >= abs(after)):
            return None
        i = latest
        signal = "근접"
    ratio = volume_ratio(frame["volume"], i)
    if e.get("volume_only") and (ratio is None or ratio < 1.5):
        return None
    return MAEvent(p, signal, float(ma.iloc[-1]), float(close.iloc[-1]), ratio, i != latest)


@dataclass(frozen=True)
class MAEvent:
    period: int
    signal: str
    average: float
    close: float
    volume: float | None
    confirmed: bool

    @property
    def icon(self):
        return {"상향 돌파": "🟢", "하향 이탈": "🔴", "근접": "🔔"}[self.signal]

    def label(self, unit):
        suffix = {"day": "일선", "week": "주선", "month": "개월선"}.get(unit, "봉선")
        return f"{self.period}{suffix}"

    def distance(self):
        if self.average <= 0:
            return ""
        if self.close == self.average:
            return "선과 일치"
        pct = abs(self.close / self.average - 1) * 100
        value = f"{pct:.2f}%" if pct >= 0.005 else "0.01% 미만"
        return f"{value} {'위' if self.close > self.average else '아래'}"

    def explain(self):
        if self.close == self.average:
            return "다음 봉도 이평선에 닿아 마감했어요." if self.confirmed else "종가가 이평선에 닿았어요."
        gap = self.distance()
        if not gap:
            return "이평선과의 거리 계산 불가"
        if self.signal == "근접":
            return f"종가가 이평선 {gap}까지 가까워졌어요."
        if self.confirmed:
            return f"다음 봉도 이평선 {gap}에서 마감했어요."
        if self.signal == "상향 돌파":
            return f"이평선을 넘어 {gap}에서 마감했어요."
        return f"이평선을 밑돌아 {gap}에서 마감했어요."

    def volume_text(self):
        if self.volume is None:
            return ""
        tag = "신호 봉 거래량" if self.confirmed else "거래량"
        heat = "🔥 " if self.volume >= 1.5 else ""
        return f"{heat}{tag} {self.volume:.2f}배"


def money(entry, value):
    market = entry.get("market", "kr")
    code = str(entry["code"])
    if market == "us":
        return f"${value:,.2f}" if abs(value) >= 1 else "$" + number(value)
    if market == "crypto" and not code.startswith("KRW-"):
        return f"{number(value)} {code.split('-')[0]}"
    if abs(value) >= 1000:
        return f"{value:,.0f}원"
    if abs(value) >= 1:
        return f"{value:,.2f}".rstrip("0").rstrip(".") + "원"
    return number(value) + "원"


def symbol(entry):
    code = str(entry["code"])
    name = entry.get("name") or code
    if name == code:
        name = {"KRW-BTC":"비트코인", "005930":"삼성전자", "000660":"SK하이닉스",
                "NVDA":"엔비디아", "GOOGL":"알파벳", "TSM":"TSMC"}.get(code, code)
    return " ".join(str(name).split())[:24]


def calc_rsi(df, period=14):
    """RSI 계산. 마지막 값만 반환."""
    if df.empty or len(df) < period + 1:
        return None
    delta = df["close"].diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.rolling(period).mean()
    avg_loss = loss.rolling(period).mean()
    if avg_loss.iloc[-1] == 0:
        return 100.0 if avg_gain.iloc[-1] > 0 else None
    rs = avg_gain.iloc[-1] / avg_loss.iloc[-1]
    rsi = 100 - (100 / (1 + rs))
    return float(rsi) if isfinite(rsi) else None


def prior_range(frame):
    """Simple mean true range for the previous 14 finished bars, excluding this bar."""
    if len(frame) < 16:
        return None
    bars = frame.iloc[-16:-1]
    previous = bars["close"].iloc[:-1].to_numpy()
    high = bars["high"].iloc[1:].to_numpy()
    low = bars["low"].iloc[1:].to_numpy()
    ranges = []
    for h, l, c in zip(high, low, previous):
        if not all(map(isfinite, (h, l, c))) or h < l:
            return None
        ranges.append(max(h, c) - min(l, c))
    result = sum(ranges) / 14
    return result if result > 0 and isfinite(result) else None


def averages(close):
    values = {}
    for n in TREND_PERIODS:
        if len(close) >= n:
            value = close.iloc[-n:].mean(skipna=False)
            if isfinite(value):
                values[n] = value
    return values


def order_text(close):
    values = averages(close)
    if len(values) != 3:
        return ""
    order = sorted(values, key=values.get, reverse=True)
    result = str(order[0])
    for left, right in zip(order, order[1:]):
        result += ("=" if values[left] == values[right] else ">") + str(right)
    return result


def alignment_parts(values, scale):
    """20/60, 20/120 and 60/120 earn up to 12, 10 and 8 signed points."""
    parts = {}
    for a, b in MA_PAIRS:
        key = f"ma{a}_{b}"
        parts[key] = None
        if a in values and b in values and scale is not None and scale > 0:
            weight = (MA_WEIGHTS[a] + MA_WEIGHTS[b]) / 2
            parts[key] = weight * tanh((values[a] - values[b]) / (2 * scale))
    return parts


def _components(scale, gap, high, low, price, means, earlier, ratio, rsi):
    """Signed trend evidence. A missing component invalidates the observation."""
    parts = dict.fromkeys(("breakout", "position", "slope", "volume", "rsi"))
    if gap == 0:
        parts["breakout"] = parts["volume"] = 0.0
    elif gap is not None and isfinite(gap) and scale is not None:
        strength = tanh(gap / scale)
        parts["breakout"] = 25 * strength
        if ratio is not None and isfinite(ratio) and ratio >= 0:
            parts["volume"] = 15 * strength * min(1.0, ratio / 2)
    if all(map(isfinite, (high, low, price))) and low <= price <= high:
        span = max(high - low, (scale or 0) / 4)
        parts["position"] = 10 * (2 * price - high - low) / span if span else 0.0
    parts.update(alignment_parts(means, scale))
    if scale is not None and 20 in means and earlier is not None and isfinite(earlier):
        parts["slope"] = 10 * tanh((means[20] - earlier) / scale)
    if rsi is not None and isfinite(rsi) and 0 <= rsi <= 100:
        parts["rsi"] = 10 * max(-1.0, min(1.0, (rsi - 50) / 30))
    return parts


def score_parts(frame, gap, ratio, rsi, *, show_trend=True):
    """Single-bar version for checking the rolling calculation."""
    close = frame["close"]
    last = frame.iloc[-1]
    earlier = close.iloc[-25:-5].mean(skipna=False) if len(frame) >= 25 else None
    return _components(prior_range(frame), gap, last["high"], last["low"], last["close"],
                       averages(close) if show_trend else {}, earlier, ratio, rsi)


def signal_scores(parts):
    values = [v for v in parts.values() if v is not None and isfinite(v)]
    buy = sum(max(0.0, v) for v in values)
    sell = sum(max(0.0, -v) for v in values)
    return round(buy, 1), round(sell, 1), len(values) != len(parts)


def trend_raw(frame):
    """Compute at most 258 values without a DataFrame slice per historical bar."""
    import numpy as np
    f = frame.tail(TREND_HISTORY)
    c, h, l, v = (f[k].astype(float) for k in ("close", "high", "low", "volume"))
    tr = (np.maximum(h, c.shift()) - np.minimum(l, c.shift())).where(h >= l)
    scale = tr.shift().rolling(14).mean()
    volume = v / v.shift().rolling(VOLUME_PERIOD).mean().replace(0, np.nan)
    change = c.diff()
    movement = change.abs().rolling(14).sum()
    rsi = 100 * change.clip(lower=0).rolling(14).sum() / movement.replace(0, np.nan)
    ma = [c.rolling(n).mean() for n in TREND_PERIODS]
    values = []
    series = (scale, c, h, l, volume, rsi, ma[0].shift(5), *ma)
    for width, price, high, low, ratio, r, earlier, a, b, z in zip(
            *(x.to_numpy()[119:] for x in series)):
        if width <= 0 or not all(map(isfinite, (width, price, high, low, ratio, r, earlier, a, b, z))):
            values.append(None)
            continue
        parts = _components(width, price-a, high, low, price, {20:a,60:b,120:z}, earlier, ratio, r)
        pos, neg, partial = signal_scores(parts)
        values.append(None if partial else round(pos-neg, 1))
    return values


def trend_ranks(values):
    """Oldest to newest. Each observation has its own strictly earlier reference."""
    ranks = []
    for i in range(len(values)-CHANGE_BARS-1, len(values)):
        if i < MIN_REFERENCE or values[i] is None:
            ranks.append(None)
            continue
        past = [x for x in values[max(0, i-RANK_WINDOW):i] if x is not None]
        if len(past) < MIN_REFERENCE:
            ranks.append(None)
            continue
        lower = sum(x < values[i] for x in past)
        tied = past.count(values[i])
        ranks.append(round(100 * (lower + tied / 2) / len(past), 1))
    return ranks


def trend_label(value):
    for floor, label in ((90,"매우 강한 상승"), (75,"강한 상승"), (60,"상승"),
                         (40,"방향 불분명"), (25,"하락"), (10,"강한 하락")):
        if value >= floor:
            return label
    return "매우 강한 하락"


def heat_line(rsi):
    if rsi is None or not isfinite(rsi) or not 0 <= rsi <= 100:
        return "🌡 RSI(14) 판정 불가"
    state = "과열" if rsi >= 70 else "침체" if rsi <= 30 else "중립"
    shown = f"{rsi:.1f}"
    if state == "중립" and shown in ("30.0", "70.0"):
        shown = ">30" if rsi < 50 else "<70"
    return f"🌡 {state} · RSI(14) {shown}"


def trend_panel(frame, unit="day", rsi=None):
    """Use one continuous measure for all event types, including intraday catch-up."""
    values = trend_raw(frame) if len(frame) >= 120 + MIN_REFERENCE else []
    ranks = trend_ranks(values)
    now = ranks[-1]
    if now is None:
        reason = "이력 부족" if len(frame) < 120 + MIN_REFERENCE else "유효 데이터 부족"
        lines = [f"📊 추세 강도·변화 · {reason}"]
    else:
        labels = {"day":("전일","5일 전"), "price":("전일","5일 전"),
                  "week":("전주","5주 전"), "month":("전월","5개월 전")}
        one, five = labels.get(unit, ("직전 봉","5봉 전"))
        def delta(old):
            if old is None:
                return "자료 부족"
            return f"{now-old:+.1f}점" if now != old else "보합"
        lines = [f"📊 추세 강도 {now:.1f}/100 · {trend_label(now)}",
                 f"추세 변화  {one} {delta(ranks[-2])} · {five} {delta(ranks[0])}"]
        if None not in ranks:
            lines.append("흐름  " + " → ".join(f"{x:.0f}" for x in ranks))
    lines.append(heat_line(calc_rsi(frame) if rsi is None else rsi))
    return "\n".join(lines)


def context_summary(kinds, alignment, ratio=None):
    """One or two lines from this closed bar, without forecasting the next one."""
    kinds = set(kinds)
    up = kinds == {"up"}
    down = kinds == {"down"}
    opposed = (up and alignment == "역배열") or (down and alignment == "정배열")
    if len(kinds) != 1:
        lead = "이평선마다 신호가 달라요."
    elif "touch" in kinds:
        lead = "종가가 선에 닿아 방향은 아직 불분명해요."
    elif "near" in kinds:
        lead = "이평선에 가까워졌지만 아직 넘지 않았어요."
    elif "band" in kinds:
        lead = "밴드에 닿은 것만으로 반전을 판단하긴 일러요."
    elif up:
        lead = {"역배열": "역배열 속 반등 신호예요.",
                "정배열": "상승 신호와 정배열이 같은 방향이에요.",
                "혼조": "상승 신호가 나왔지만 이평선은 혼조예요."}.get(alignment, "상승 쪽 신호가 나왔어요.")
    elif down:
        lead = {"정배열": "정배열 속 조정 신호예요.",
                "역배열": "하락 신호와 역배열이 같은 방향이에요.",
                "혼조": "하락 신호가 나왔지만 이평선은 혼조예요."}.get(alignment, "하락 쪽 신호가 나왔어요.")
    else:
        return ""

    change = None
    if ratio is not None and isfinite(ratio) and ratio >= 0:
        # Use the same rounding as the displayed volume multiple.
        change = round(float(f"{ratio:.2f}") * 100) - 100
    if opposed:
        direction = "상승" if up else "하락"
        setup = "역배열 속 반등" if up else "정배열 속 조정"
        if change:
            sign = "−" if change < 0 else "+"
            lead = f"{setup} · 평균 대비 거래량 {sign}{abs(change)}%"
        return lead + f"\n{direction} 전환은 아직 불분명해요."
    if change is not None and change != 0:
        level = "많아요" if change > 0 else "적어요"
        return lead + f"\n거래량은 평균보다 {abs(change)}% {level}."
    return lead


def indicator_context(signal, frame, unit):
    if "BB" in signal:
        kind = "band"
    elif "골든" in signal or "상향" in signal:
        kind = "up"
    elif "데드" in signal or "하향" in signal:
        kind = "down"
    else:
        kind = "unknown"
    ratio = volume_ratio(frame["volume"], len(frame) - 1)
    rsi = calc_rsi(frame)
    return trend_panel(frame, unit, rsi), context_summary([kind], trend(frame["close"]), ratio)


def ma_context(batch, alignment, rsi, frame, unit="day"):
    kinds = {"상향 돌파":"up", "하향 이탈":"down", "근접":"near"}
    directions = ["touch" if e.close == e.average else kinds[e.signal] for e in batch]
    # Confirmation can use the prior bar's volume. Never mix different measurement times.
    samples = {(event.confirmed, event.volume) for event in batch}
    ratio = batch[0].volume if len(samples) == 1 else None
    return trend_panel(frame, unit, rsi), context_summary(directions, alignment, ratio)


def telegram_payload(chat, text):
    """Keep watchlist strings as plain text. Only our own markup reaches Telegram."""
    lines = escape(text, quote=False).splitlines()
    if lines:
        lines[0] = f"<b>{lines[0]}</b>"
    for i, line in enumerate(lines[1:], 1):
        if line.startswith("종가  "):
            lines[i] = f"종가  <b>{line[4:]}</b>"
        elif line.startswith(("📌 ", "📊 추세 ", "💰 ", "▪ ")):
            lines[i] = f"<b>{line}</b>"
        elif line.startswith("💡 "):
            lines[i] = f"<blockquote>{line[2:]}</blockquote>"
    return {"chat_id": chat, "text": "\n".join(lines), "parse_mode": "HTML"}


def caption(entry, unit_label, stamp):
    code = str(entry["code"])
    return " · ".join(([code] if symbol(entry) != code else []) + [unit_label, stamp])


def ma_messages(events, unit_label, stamp, frame, extras=""):
    """Group the signals for one asset and closed candle without repeating shared metrics."""
    rsi = calc_rsi(frame)
    groups = {}
    for idx, (entry, event, alignment) in enumerate(events):
        key = (None if entry.get("merge_ma", True) else idx, entry.get("show_trend", True))
        group = groups.setdefault(key, (entry, alignment, []))[2]
        if event not in group:
            group.append(event)

    for (_, show), (entry, alignment, group) in groups.items():
        # Bound even multi-rule alerts well below Telegram's message length limit.
        for start in range(0, len(group), 12):
            batch = group[start:start+12]
            first = batch[0]
            unit = entry["ma_unit"]
            same = len({item.signal for item in batch}) == 1
            if len(batch) == 1:
                title = f"{first.icon} {symbol(entry)} · {first.label(unit)} {first.signal}"
            elif same:
                title = f"{first.icon} {symbol(entry)} · 이평선 {len(batch)}개 {first.signal}"
            else:
                title = f"📊 {symbol(entry)} · 이평선 신호 {len(batch)}개"
            if unit not in ("day", "week", "month"):
                title = title.replace(" · ", f" · {unit_label} ", 1)
            panel, summary = ma_context(batch, alignment if show else None, rsi, frame, unit)
            lines = [title, panel, f"종가  {money(entry, first.close)}"]
            for event in batch:
                line = f"{event.label(unit)}  {money(entry, event.average)}"
                if len(batch) > 1:
                    if not same:
                        line = f"{event.icon} {line} · {event.signal}"
                    line += f" · {event.distance()}"
                    if event.confirmed:
                        line += " (확인)"
                lines.append(line)
            if len(batch) == 1:
                lines.append("💡 " + first.explain())
            else:
                if all(e.close > e.average for e in batch):
                    lines.append("💡 종가가 모든 기준선 위에 있어요.")
                elif all(e.close < e.average for e in batch):
                    lines.append("💡 종가가 모든 기준선 아래에 있어요.")
                else:
                    lines.append("💡 각 수치는 종가와 이평선의 차이예요.")
            stats = list(dict.fromkeys(item.volume_text() for item in batch if item.volume_text()))
            if show and alignment != "이력 부족":
                stats.append(f"{alignment} {order_text(frame['close'])}")
            if stats:
                lines.append("  ·  ".join(stats))
            if extras:
                lines.append(extras)
            lines.append("📌 " + summary)
            lines.append(caption(entry, unit_label, stamp))
            yield "\n".join(lines)
