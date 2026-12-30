"""Closed-candle trend strength. No I/O, broker orders or Telegram polling."""
from bisect import bisect_right
from math import isfinite, sqrt, tanh
from statistics import fmean, pstdev

from alert_rules import symbol

UNITS = ("5m", "15m", "30m", "hour", "day", "week", "month")
PRESETS = {"crypto": [5, 5, 10, 20, 35, 20, 5],
           "stock": [3, 4, 6, 12, 40, 25, 10],
           "index": [1, 1, 3, 5, 30, 35, 25]}
MODES = dict(watch="silent", warning="sound", danger="sound",
             urgent="sound", crash="sound", recovery="silent", breakout="silent")
NAMES = ("강한 하락", "하락", "중립", "상승", "강한 상승")
DOTS = ("🔴", "🟠", "🟡", "🟢", "🟢")
LEVEL = ("watch", "warning", "danger", "urgent")
TITLES = dict(watch="하락 주의", warning="하락 경고", danger="하락 위험",
              urgent="긴급 경고", crash="급락 감지", recovery="추세 회복", breakout="상향 돌파")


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


DAILY_MODEL = "medium-atr-v1"


def daily_measure(rows):
    """Map the signed medium horizon score to 0..100 for the daily slot only."""
    base = measure(rows)
    if not base:
        return None
    base["model"] = DAILY_MODEL
    c = [float(r[4]) for r in rows[-125:]]
    # The latest candle must not dilute the denominator of its own move.
    tr = [max(r[2],prev[4])-min(r[3],prev[4])
          for prev,r in zip(rows[-16:-2],rows[-15:-1])]
    v = fmean(tr)
    means = {n:fmean(c[-n:]) for n in (20,60,120) if len(c)>=n}
    base.update(periods=list(means),
                below=[n for n,x in means.items() if c[-1]<x],
                above=[n for n,x in means.items() if c[-1]>x])
    if v<=0:
        # Flat histories have no meaningful volatility unit.
        base["score"]=50.
        return base
    a=means[20]
    raw=15*tanh((a-fmean(c[-25:-5]))/v) if len(c)>=25 else 0.
    if 60 in means:
        b=means[60]
        raw+=15*tanh((a-b)/(2*v))+20*tanh((c[-1]-b)/(2*v))
        if len(c)>=70:
            raw+=25*tanh((b-fmean(c[-70:-10]))/v)
        if 120 in means:
            z=means[120]
            raw+=10*tanh((a-z)/(2*v))+15*tanh((b-z)/(2*v))
    base["score"]=round(50+raw/2,2)
    return base


def quick_change(rows,unit):
    """Keep crash detection available before a full trend score exists."""
    n = 3 if unit=="5m" else 1
    if len(rows)<=n or min(rows[-1][4],rows[-1-n][4])<=0:
        return None
    field="change3" if unit=="5m" else "change"
    return {"t":int(rows[-1][0]),field:round(100*(rows[-1][4]/rows[-1-n][4]-1),3)}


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


def crash_events(parts, old, profile, ts):
    """Each source owns its own closed-bar cursor and episode. No shared cooldown."""
    limit = {"crypto":3,"stock":2.5,"index":1.5}[profile]
    states = dict(old.get("crashes",{}))
    events = []
    for unit,field,threshold,label in (("5m","change3",limit,"5분봉 3개"),
                                       ("day","change",2*limit,"일봉")):
        bar = parts.get(unit)
        if not bar:
            continue
        last = states.get(unit)
        if last is None:
            # Migrate the previous one-bit cache from the two actual observations.
            prev = old.get("parts",{}).get(unit)
            last = ({"t":prev["t"],"active":prev[field]<=-threshold}
                    if prev else {"t":0,"active":False})
        t=bar["t"]
        if t<=last["t"]:
            states[unit]=last
            continue
        active=bar[field]<=-threshold
        states[unit]={"t":t,"active":active}
        # Each newly closed day is independent. Contiguous 5m windows make one shock.
        fresh = unit=="day" or not last["active"] or t-last["t"]>3600
        # Do not replay an old Friday drop if the cache is first restored on Sunday.
        if active and fresh and ts-t <= (86400 if unit=="day" else 3600):
            events.append(f"{label} {abs(bar[field]):.1f}% 하락")
    return states,events


def crossings(day, prev):
    if not day or not prev or day["t"]<=prev["t"]:
        return set(),set()
    known=set(day["periods"]) & set(prev["periods"])
    prior_below=set(prev["below"])
    prior_above=set(prev.get("above",known-prior_below))
    up=(known & prior_below) - set(day["below"])
    down=(known & prior_above) - set(day.get("above",known-set(day["below"])))
    return up,down


def ma_text(periods):
    return "·".join(map(str,sorted(periods)))+"일선"


def advance(entry, parts, old, ts, send):
    """One merged message per asset. Only commit after successful delivery."""
    weights,modes = config(entry)
    used = {u:parts[u] for u,w in zip(UNITS,weights)
            if w and parts.get(u) and parts[u].get("score") is not None}
    score,groups = combine(used,weights)
    previous = old.get("parts",{})
    signature = [entry["profile"],weights,{u:p["periods"] for u,p in used.items()}]
    # A newly available timeframe/MA does not invalidate earlier observations.
    reset = (old.get("score") is None or old.get("signature",[])[:2]!=signature[:2]
             or ts-old.get("ts",0)>5*86400 or
             ("day" in previous and "day" in used and
              previous["day"].get("model")!=used["day"].get("model")))
    crashes,shocks = crash_events(parts,old,entry["profile"],ts)
    history = [] if reset else [x for x in old["history"] if ts-x[0]<=5*86400]
    prior = next((s for t,s in reversed(history) if t<=ts-86400),None)
    ref = prior if prior is not None else history[0][1] if history else score
    delta = score-ref if score is not None else 0
    if score is not None and (not history or ts-history[-1][0]>=900):
        history.append([ts,score])
    floor = score if reset or score is None else min(old["floor"],score)
    last = old.get("last",{})
    current = dict(ts=ts,score=score,delta=delta,groups=groups,parts=used,
                   history=history,signature=signature,crashes=crashes,last=last,floor=floor)
    changed = [u for u in used if u in previous and used[u]["t"]>previous[u]["t"]]
    # A custom zero daily weight only removes its contribution to the score.
    day = parts.get("day")
    current["daily_cross"] = (day if day and "periods" in day else
                              old.get("daily_cross",previous.get("day")))
    up,broken = crossings(current["daily_cross"],old.get("daily_cross",previous.get("day")))
    if not weights[4]:
        broken=set()
    turns = sum(previous[u]["score"]>40>=used[u]["score"] for u in changed)
    spike = any(used[u]["spike"] for u in changed)
    rank = 0
    recovery = False
    if not reset and changed and score is not None:
        drop = max(-delta,old["score"]-score)
        points = priority(score,drop,broken,turns,spike)
        if (60 in broken and score<60) or (old["score"]>40>=score and drop>=5):
            points=max(45,points)
        if old["score"]>20>=score:
            points=max(60,points)
        if broken or score<old["score"] or turns:
            rank=bisect_right([45,60,75,90],points)
        recovery = floor<=40 and score>=50 and score-floor>=12 and score>old["score"]
        if recovery:
            current["floor"]=score
    if 120 in broken:
        rank=max(rank,2)
    # Apply repetition suppression to ordinary weakness only. Distinct confirmed
    # daily crossings and each new shock have their own bar/episode deduplication.
    if rank and last and 120 not in broken and rank<=last["rank"]:
        age=ts-last["ts"]
        if age<3600 or (age<86400 and rank==last["rank"] and
                        score>last["score"]-10 and not broken):
            rank=0

    kinds=[]
    reasons=[]
    if shocks and modes["crash"]!="off":
        kinds.append("crash")
        reasons.extend(shocks)
    if rank and modes[LEVEL[rank-1]]!="off":
        kinds.append(LEVEL[rank-1])
        current["last"]=dict(ts=ts,rank=rank,score=score,ma=max(broken,default=0))
        if not broken and not reasons:
            if turns>=2:
                reasons.append(f"{turns}개 주기에서 하락세로 전환")
            elif spike:
                reasons.append("거래량 증가와 추세 약화")
            else:
                reasons.append("종합 추세 약화")
    if broken and kinds:
        reasons.append(ma_text(broken)+" 하향 이탈")
    if up and modes["breakout"]!="off":
        kinds.append("breakout")
        reasons.append(ma_text(up)+" 상향 돌파")
    if recovery and modes["recovery"]!="off" and not kinds:
        kinds.append("recovery")
        reasons.append("하락 구간을 벗어나 추세가 회복되고 있습니다.")
    if not kinds:
        return current,0
    kind=kinds[0]
    tag = "🟢" if kind in ("breakout","recovery") else (
        "🚨" if kind=="crash" or rank>=4 else "🔴" if rank>=2 else "🟡")
    suffix="전일 대비" if prior is not None else "첫 검사 대비"
    trend="📊 추세 계산 대기" if score is None else f"📊 추세 {score}점"
    if not reset and score is not None:
        trend+=f"  {'▲' if delta>0 else '▼' if delta<0 else '—'}{abs(delta)} ({suffix})"
    text = (f"{tag} {symbol(entry)} | {TITLES[kind]}\n{trend}\n"
            f"{describe(groups)}\n💡 {' · '.join(reasons)}")
    if not send(text,silent=all(modes[k]=="silent" for k in kinds)):
        raise RuntimeError("telegram send failed")
    return current,1
