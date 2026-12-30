"""Closed-candle trend strength. No I/O, broker orders or Telegram polling."""
from bisect import bisect_right
from math import isfinite, sqrt
from statistics import fmean, pstdev

from alert_rules import symbol

UNITS = ("5m", "15m", "30m", "hour", "day", "week", "month")
PRESETS = {"crypto": [5, 5, 10, 20, 35, 20, 5],
           "stock": [3, 4, 6, 12, 40, 25, 10],
           "index": [1, 1, 3, 5, 30, 35, 25]}
MODES = dict(watch="silent", warning="sound", danger="sound",
             urgent="sound", crash="sound", recovery="silent")
NAMES = ("강한 하락", "하락", "중립", "상승", "강한 상승")
DOTS = ("🔴", "🟠", "🟡", "🟢", "🟢")
LEVEL = ("watch", "warning", "danger", "urgent")
TITLES = dict(watch="하락 주의", warning="하락 경고", danger="하락 위험",
              urgent="긴급 경고", crash="급락 감지", recovery="추세 회복")


def profiles(watch):
    return [e for e in watch if e.get("strategy") == "trend" and e.get("enabled", True)]


def config(e):
    preset = PRESETS[e["profile"]]
    weights = e.get("weights", preset)
    modes = {**MODES, **e.get("alerts", {})}
    if (not isinstance(weights, list) or len(weights) != 7
            or any(type(w) is not int or not 0 <= w <= 100 for w in weights)
            or sum(weights) != 100 or set(modes) != set(MODES)
            or any(x not in ("off", "silent", "sound") for x in modes.values())):
        raise ValueError("invalid weights or alerts")
    return weights, modes


def clamp(x):
    return max(-1., min(1., x))


def gap_strength(gap):
    # Piecewise interpolation through 0, .5, 1, 2 and 3 percent.
    x = abs(gap)
    return (1 if gap >= 0 else -1) * min(1, x*50, .25+x*25)


def measure(rows):
    """Rows in rising order [closed timestamp, open, high, low, close, volume]."""
    if len(rows) < 24:
        return None
    r = rows[-125:]
    c = [float(x[4]) for x in r]
    if any(not isfinite(x) or x <= 0 for x in c) or any(
            not isfinite(x[i]) or x[i] < 0 for x in r for i in (2, 3, 5)):
        raise ValueError("bad price")
    price = c[-1]
    # A 20/60 pair can be used before a young asset has 120 monthly closes.
    ma, old = {}, {}
    for n in (20, 60, 120):
        if len(c) >= n + 3:
            ma[n], old[n] = fmean(c[-n:]), fmean(c[-n-3:-3])
    ret = [b/a-1 for a,b in zip(c[-24:-4], c[-23:-3])]
    scale = max(.002, pstdev(ret))
    gap = sum(w*gap_strength(price/ma[n]-1) for n,w in ((20,5),(60,10),(120,15)) if n in ma)
    order = sum(w*((ma[a] > ma[b]) - (ma[a] < ma[b]))
                for a,b,w in ((20,60,5),(20,120,6),(60,120,9)) if b in ma)
    slope = sum(w*clamp((ma[n]/old[n]-1)/(scale*sqrt(3/n)))
                for n,w in ((20,4),(60,6),(120,10)) if n in ma)
    hi, lo = max(x[2] for x in r[-60:]), min(x[3] for x in r[-60:])
    dd = max(0., 1-price/hi) if hi else 0.
    draw = 3*bisect_right([.02,.05,.10,.15,.20], round(dd, 9))
    # No directional bonus for a motionless or sideways series.
    position = (15-draw)*max(0, clamp((price/ma[20]-1)/scale)) - draw
    speed = clamp((price/c[-4]-1)/(2*sqrt(3)*scale))
    avgvol = fmean(x[5] for x in r[-21:-1])
    ratio = r[-1][5]/avgvol if avgvol > 0 else 0
    volume = max(0,clamp(ratio-1))*clamp((price/c[-2]-1)/scale)
    strength = 50 + .5*(gap+order+slope+position+10*speed+5*volume)
    return dict(t=int(r[-1][0]), score=round(max(0,min(100,strength)),2),
                below=[n for n,v in ma.items() if price < v],
                periods=list(ma), spike=bool(volume <= -.5),
                change=round(100*(price/c[-2]-1),3),
                change3=round(100*(price/c[-4]-1),3))


def band(x):
    return bisect_right([21,41,60,80], round(x))


def combine(parts, weights):
    def avg(indexes):
        pairs = [(parts[UNITS[i]]["score"], weights[i]) for i in indexes
                 if weights[i] and parts.get(UNITS[i])]
        if pairs:
            return round(sum(x*w for x,w in pairs)/sum(w for _,w in pairs))
    return avg(range(7)), [avg(range(4)),avg([4]),avg([5,6])]


def describe(groups):
    return "  ".join(label+" "+("—" if x is None else DOTS[band(x)]+
        ("상승" if x>=60 else "하락" if x<=40 else "중립"))
        for label,x in zip(("단기","중기","장기"), groups))


def priority(score, drop, broken, turns, spike):
    shift = (0,5,10,15,23,30)[bisect_right([5,10,15,20,30],drop)]
    ma = max([0]+[{20:5,60:12,120:20}[n] for n in broken])
    return round((100-score)/4 + shift + ma + min(15, turns*5) + 10*spike)


def crash_event(parts, profile):
    limit = {"crypto":3,"stock":2.5,"index":1.5}[profile]
    short, day = parts.get("5m"), parts.get("day")
    if short and short["change3"] <= -limit:
        return f"5분봉 3개 동안 {short['change3']:.1f}% 하락했습니다."
    if day and day["change"] <= -2*limit:
        return f"직전 일봉 대비 {day['change']:.1f}% 하락했습니다."
    return ""


def advance(entry, parts, old, ts, send):
    """Advance once per snapshot. Only commit delivered (or intentionally muted) events."""
    weights,modes = config(entry)
    used = {u:parts[u] for u,w in zip(UNITS,weights) if w and parts.get(u)}
    score,groups = combine(used,weights)
    if score is None:
        raise ValueError("no weighted closes")
    signature = [entry["profile"],weights,{u:p["periods"] for u,p in used.items()}]
    previous = old.get("parts",{})
    baseline = (signature != old.get("signature") or ts-old.get("ts",0)>5*86400)
    history = [] if baseline else [x for x in old["history"] if ts-x[0]<=5*86400]
    # For weekends/holidays use the last available trading observation.
    ref = next((s for t,s in reversed(history) if t<=ts-86400),
               history[0][1] if history else score)
    delta = score-ref
    if not history or ts-history[-1][0]>=900:
        history.append([ts,score])
    crash = crash_event(parts,entry["profile"])
    current = dict(ts=ts,score=score,delta=delta,groups=groups,parts=used,
                   history=history,signature=signature,crash=bool(crash),
                   last=old.get("last",{}), floor=old.get("floor",score))
    if baseline:
        current.update(floor=score,last={})
        return current,0
    changed = [u for u in used if used[u]["t"]>previous[u]["t"]]
    day = used.get("day",{})
    broken = (set(day["below"])-set(previous["day"]["below"])) if "day" in changed else set()
    turns = sum(previous[u]["score"]>40>=used[u]["score"] for u in changed)
    spike = any(used[u]["spike"] for u in changed)
    drop = max(-delta,old["score"]-score)
    points = priority(score,drop,broken,turns,spike)
    # A confirmed 120-day break is protected even when shorter frames stay strong.
    if 120 in broken:
        points = max(60,points)
    elif (60 in broken and score<60) or (old["score"]>40>=score and drop>=5):
        points = max(45,points)
    if old["score"]>20>=score:
        points = max(60,points)
    rank = bisect_right([45,60,75,90],points)
    floor = min(current["floor"],score)
    current["floor"] = floor
    last = current["last"]
    reason = ""
    if crash and not old.get("crash") and modes["crash"]!="off":
        kind,rank,reason = "crash",5,crash
    elif rank and changed and (broken or score < old["score"] or turns):
        kind = LEVEL[rank-1]
        if broken:
            reason = "일봉 종가가 "+ "·".join(map(str,sorted(broken)))+"일선 아래로 내려갔습니다."
        elif turns>=2:
            reason = f"{turns}개 봉 주기에서 하락세로 돌아섰습니다."
        elif spike:
            reason = "거래량이 늘면서 추세가 약해졌습니다."
        else:
            reason = "종합 추세가 "+NAMES[band(score)]+" 구간으로 약해졌습니다."
    elif changed and floor<=40 and score>=50 and score-floor>=12 and score>old["score"]:
        kind,rank = "recovery",0
        current["floor"] = score
        reason = "하락 구간을 벗어나 추세가 회복되고 있습니다."
    else:
        return current,0
    age = ts-last.get("ts",0)
    escalated = rank>last.get("rank",-1) or (120 in broken and last.get("ma",0)<120)
    # No identical alarms for oscillation around a threshold. A new shock may bypass.
    if last and not escalated and kind!="recovery":
        if age<3600 or (age<86400 and rank==last["rank"] and
                        score>last["score"]-10 and not broken):
            return current,0
    if modes[kind]=="off":
        return current,0
    tag = "🟢" if kind=="recovery" else ("🚨" if rank>=4 else "🔴" if rank>=2 else "🟡")
    delta_label = ("▲" if delta>0 else "▼" if delta<0 else "—")+str(abs(delta))
    suffix = "전일 대비" if any(t<=ts-86400 for t,_ in history) else "첫 검사 대비"
    text = (f"{tag} {symbol(entry)} | {TITLES[kind]}\n"
            f"📊 추세 {score}점  {delta_label} ({suffix})\n"
            f"{describe(groups)}\n💡 {reason}")
    if not send(text, silent=modes[kind]=="silent"):
        raise RuntimeError("telegram send failed")
    current["last"] = dict(ts=ts,rank=rank,score=score,ma=max(broken,default=0))
    return current,1
