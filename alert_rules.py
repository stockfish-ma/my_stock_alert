"""Shared closing-bar MA rules. No market, network or clock dependencies."""
from math import isfinite
from dataclasses import dataclass
from html import escape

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


def signal_scores(kinds, alignment, ratio, rsi):
    """Directional evidence in points. Neutral evidence is never redistributed."""
    kinds = set(kinds)
    buy = 30 if alignment == "정배열" else 0
    sell = 30 if alignment == "역배열" else 0
    valid_rsi = rsi is not None and isfinite(rsi) and 0 <= rsi <= 100
    if valid_rsi:
        if rsi >= 55:
            buy += 10
        elif rsi <= 45:
            sell += 10

    valid_volume = ratio is not None and isfinite(ratio) and ratio >= 0
    # Only a directional event can earn a volume bonus, once per group.
    directional = kinds == {"up"} or kinds == {"down"}
    if directional:
        points = 40
        if valid_volume:
            points += 20 if ratio >= 1.5 else 10 if ratio >= 1.0 else 0
        if kinds == {"up"}:
            buy += points
        else:
            sell += points
    partial = (alignment not in ("정배열", "역배열", "혼조") or not valid_rsi
               or (directional and not valid_volume))
    return buy, sell, partial


def score_line(kinds, alignment, ratio, rsi):
    buy, sell, partial = signal_scores(kinds, alignment, ratio, rsi)
    return f"🟢 매수 {buy}점  │  🔴 매도 {sell}점" + (" · 일부" if partial else "")


def context_summary(kinds, alignment, ratio=None, rsi=None):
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
    if rsi is not None and isfinite(rsi):
        if rsi >= 70:
            return lead + "\nRSI는 과매수 구간이에요."
        if rsi <= 30:
            return lead + "\nRSI는 과매도 구간이에요."
    if change is not None and change != 0:
        level = "많아요" if change > 0 else "적어요"
        return lead + f"\n거래량은 평균보다 {abs(change)}% {level}."
    return lead


def indicator_context(signal, frame):
    if "BB" in signal:
        kind = "band"
    elif "골든" in signal or "상향" in signal:
        kind = "up"
    elif "데드" in signal or "하향" in signal:
        kind = "down"
    else:
        kind = "unknown"
    ratio = volume_ratio(frame["volume"], len(frame) - 1)
    args = ([kind], trend(frame["close"]), ratio, calc_rsi(frame))
    return score_line(*args), context_summary(*args)


def ma_context(batch, alignment, rsi):
    kinds = {"상향 돌파":"up", "하향 이탈":"down", "근접":"near"}
    directions = ["touch" if e.close == e.average else kinds[e.signal] for e in batch]
    # Confirmation can use the prior bar's volume. Never mix different measurement times.
    samples = {(event.confirmed, event.volume) for event in batch}
    ratio = batch[0].volume if len(samples) == 1 else None
    args = (directions, alignment, ratio, rsi)
    return score_line(*args), context_summary(*args)


def telegram_payload(chat, text):
    """Keep watchlist strings as plain text. Only our own markup reaches Telegram."""
    lines = escape(text, quote=False).splitlines()
    if lines:
        lines[0] = f"<b>{lines[0]}</b>"
    for i, line in enumerate(lines[1:], 1):
        if line.startswith("종가  "):
            lines[i] = f"종가  <b>{line[4:]}</b>"
        elif line.startswith(("📌 ", "🟢 매수 ")):
            lines[i] = f"<b>{line}</b>"
        elif line.startswith("💡 "):
            lines[i] = f"<blockquote>{line[2:]}</blockquote>"
    return {"chat_id": chat, "text": "\n".join(lines), "parse_mode": "HTML"}


def caption(entry, unit_label, stamp):
    code = str(entry["code"])
    return " · ".join(([code] if symbol(entry) != code else []) + [unit_label, stamp])


def ma_messages(events, unit_label, stamp, extras="", rsi=None):
    """Group the signals for one asset and closed candle without repeating shared metrics."""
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
            score, summary = ma_context(batch, alignment if show else None, rsi)
            lines = [title, score, f"종가  {money(entry, first.close)}"]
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
                stats.append(alignment)
            if stats:
                lines.append("  ·  ".join(stats))
            if extras:
                lines.append(extras)
            lines.append("📌 " + summary)
            lines.append(caption(entry, unit_label, stamp))
            yield "\n".join(lines)
