"""Scheduled, confirmed daily/weekly/monthly recaps. Independent of event triggers."""
from math import isfinite
from statistics import fmean

from alert_rules import money, symbol
from trend_engine import LABELS, atr_trend, clock, current_price

HORIZONS = {
    # MA periods, slope lookbacks, label suffix
    "day": ((20,60,120),(5,10),"일"),
    "week": ((4,12,26),(1,2),"주"),
    "month": ((6,10,12),(1,2),"개월"),
}
MARKETS = {"kr":"국내 주식","us":"미국 주식","crypto":"가상자산"}


def summarize(rows, unit):
    """Reconstruct five actual closed bars, not five scans of the latest bar."""
    periods,lags,suffix = HORIZONS[unit]
    closes = [float(row[4]) for row in rows]
    if any(not isfinite(x) or x<=0 for x in closes):
        raise ValueError("invalid close")
    # Respect the deployed daily warmup. The ATR needs 14 completed prior TRs.
    first = 24 if unit=="day" else max(16,periods[-1])
    points = [atr_trend(rows[:n],periods,lags)
              for n in range(max(first,len(rows)-4),len(rows)+1)]
    means = {str(n):fmean(closes[-n:]) for n in periods if len(rows)>=n}
    scores = [round(p[0]) for p in points]
    why = ""
    if len(scores)>1 and scores[-1]!=scores[-2]:
        old,new = points[-2:]
        if old[2].keys()!=new[2].keys():
            why = "이평선 추가 반영"
        else:
            names = (f"{periods[0]}{suffix}선 기울기","이평선 배열",
                     f"{periods[1]}{suffix}선 대비 종가",f"{periods[1]}{suffix}선 기울기")
            sign = 1 if scores[-1]>scores[-2] else -1
            _,i = max(((b-a)*sign,i) for i,(a,b) in enumerate(zip(old[1],new[1])))
            why = names[i]+(" 점수↑" if sign>0 else " 점수↓")
    # A moving-average cross can be meaningful even if the rounded score is flat.
    if len(scores)>1 and not why:
        crossed=[]
        for n,level in points[-1][2].items():
            prior=points[-2][2].get(n)
            if prior is None:
                continue
            if closes[-2]<prior and closes[-1]>=level:
                crossed.append(f"{n}{suffix}선 회복")
            elif closes[-2]>prior and closes[-1]<=level:
                crossed.append(f"{n}{suffix}선 이탈")
        if crossed:
            opposite=[str(n) for n,v in points[-1][2].items() if closes[-1]<v]
            if len(crossed)==1 and crossed[0].endswith("회복") and opposite:
                crossed.append("·".join(opposite)+suffix+"선 아래")
            why=" · ".join(crossed)
    return dict(scores=scores, means=means, why=why)


def report_lines(entry, unit, bar):
    data = bar["report"]
    scores = data["scores"]
    suffix = HORIZONS[unit][2]
    flow = " → ".join(map(str,scores)) or "점수 계산 대기"
    lines = [f"{LABELS[unit]}  {flow}"]
    if len(scores)>1:
        d = scores[-1]-scores[-2]
        if d:
            lines.append(f"{d:+}점 · {data['why']}")
        else:
            lines[0] += " (보합)"
            if data["why"]:
                lines.append(data["why"])
    prices = [f"{n}{suffix}선 {money(entry,x)}" for n,x in data["means"].items()]
    if prices:
        lines.append(" · ".join(prices))
    return lines


def interpretation(parts):
    values = [(LABELS[u],p["report"]["scores"][-1]) for u in HORIZONS
              if (p:=parts.get(u)) and p.get("report",{}).get("scores")]
    if not values:
        return ""
    def level(x):
        return "상승" if x>=60 else "하락" if x<=40 else "중립"
    states = dict((name,level(score)) for name,score in values)
    if len(states)==3 and len(set(states.values()))==1:
        return "일·주·월봉 모두 "+next(iter(states.values()))+" 구간이에요."
    if states.get("일봉")=="상승" and states.get("주봉")==states.get("월봉")=="하락":
        return "일봉은 상승 구간이지만 주·월봉은 아직 하락세예요."
    if states.get("일봉")=="하락" and states.get("주봉")==states.get("월봉")=="상승":
        return "주·월봉 상승세 속에서 일봉은 약세예요."
    return " · ".join(f"{name} {state}" for name,state in states.items())


def block(entry, units, parts, quote):
    # All units in this block closed together. Name both prices for a live market.
    bar = parts[units[0]]
    close = money(entry,bar["close"])
    heading = f"▪ {symbol(entry)} · 종가 {close}"
    change = bar.get("change")
    if change is not None:
        heading+=f" ({LABELS[units[0]]} {change:+.2f}%)"
    lines = [heading]
    live=current_price(entry,quote,bar["t"])
    if live:
        lines.append(live)
    elif entry["market"]=="crypto":
        lines.append("💰 현재가 확인 불가")
    for u in units:
        lines.extend(report_lines(entry,u,parts[u]))
    read = interpretation(parts)
    if read:
        lines.append("💡 "+read)
    return "\n".join(lines)


def due(cursors, parts, targets, modes, ts):
    """Select only a fresh, confirmed close. Commit cursors after send."""
    batches = {}
    for unit in HORIZONS:
        end = targets[unit][1]
        mode = modes["close_"+unit]
        if mode=="off" or ts-end>86400:
            cursors[unit]=end
            continue
        item = parts.get(unit)
        if (end<=cursors.get(unit,0) or end>ts or not item or
                item["t"]!=end or not item.get("report")):
            continue
        batches.setdefault((end,mode),[]).append(unit)
    return batches


def dispatch(batches, send, checkpoint, log):
    """Batch by market, close timestamp and sound setting. Never split a symbol."""
    sent = errors = 0
    for (market,end,mode),items in batches.items():
        header = f"📋 {MARKETS[market]} 마감 · {clock(end)} KST\n최근 5개 확정봉 · 과거 → 최신"
        while items:
            chunk = []
            text = header
            while items:
                next_text = text+"\n\n"+items[0][0]
                if chunk and len(next_text.encode("utf-16-le"))>7000:
                    break
                text = next_text
                chunk.append(items.pop(0))
            try:
                ok = send(text,silent=mode=="silent")
            except Exception as exc:
                log(f"{market} 마감 알림 실패 ({type(exc).__name__})")
                ok = False
            if not ok:
                errors+=1
                continue
            for _,cursors,units in chunk:
                for u in units:
                    cursors[u]=end
            checkpoint()
            sent+=1
            log(f"{market} 마감 알림 {len(chunk)}종목")
    return sent,errors
