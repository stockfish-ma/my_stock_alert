"""Closed-candle trend strength. No I/O, broker orders or Telegram polling."""
from bisect import bisect_right
from datetime import datetime, timedelta, timezone
from math import isfinite, sqrt, tanh
from statistics import fmean, pstdev

from alert_rules import heat_line, money, symbol

UNITS = ("5m", "15m", "30m", "hour", "day", "week", "month")
LABELS = dict(zip(UNITS, ("5분봉", "15분봉", "30분봉", "1시간봉", "일봉", "주봉", "월봉")))
KST = timezone(timedelta(hours=9))
PRESETS = {"crypto": [5, 5, 10, 20, 35, 20, 5],
           "stock": [3, 4, 6, 12, 40, 25, 10],
           "index": [1, 1, 3, 5, 30, 35, 25]}
MODES = dict(watch="silent", warning="sound", danger="sound",
             urgent="sound", crash="sound", recovery="silent", breakout="silent",
             close_day="silent", close_week="silent", close_month="silent")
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
    return dict(t=int(r[-1][0]), score=round(max(0,min(100,strength)),2), close=price,
                factors=[round(x/2,4) for x in (gap,order,slope,position,10*speed,5*volume)],
                below=[n for n,v in ma.items() if price < v],
                periods=list(ma), spike=bool(volume <= -.5),
                change=round(100*(price/c[-2]-1),3),
                change3=round(100*(price/c[-4]-1),3))


DAILY_MODEL = "medium-atr-v1"


def atr_trend(rows, periods, lags):
    """ATR-scaled trend and its contributions for one closed period."""
    fast,mid,slow=periods
    if len(rows)<max(16,fast):
        return None
    c=[float(r[4]) for r in rows[-125:]]
    means={n:fmean(c[-n:]) for n in periods if len(c)>=n}
    # The latest candle must not dilute the denominator of its own move.
    v=fmean(max(r[2],prev[4])-min(r[3],prev[4])
            for prev,r in zip(rows[-16:-2],rows[-15:-1]))
    if v<=0:
        return 50.,[0.]*4,means
    def slope(n,lag):
        return tanh((means[n]-fmean(c[-n-lag:-lag]))/v) if len(c)>=n+lag else 0.
    fast_slope=15*slope(fast,lags[0])
    raw=fast_slope
    alignment=gap=mid_slope=0.
    if mid in means:
        a,b=means[fast],means[mid]
        alignment=15*tanh((a-b)/(2*v))
        gap=20*tanh((c[-1]-b)/(2*v))
        raw+=alignment+gap
        mid_slope=25*slope(mid,lags[1])
        raw+=mid_slope
        if slow in means:
            z=means[slow]
            long_order=10*tanh((a-z)/(2*v))+15*tanh((b-z)/(2*v))
            raw+=long_order
            alignment+=long_order
    factors=[round(x/2,4) for x in (fast_slope,alignment,gap,mid_slope)]
    return round(50+raw/2,2),factors,means


def daily_measure(rows):
    """Map the signed medium horizon score to 0..100 for the daily slot only."""
    base = measure(rows)
    if not base:
        return None
    base["model"] = DAILY_MODEL
    c = [float(r[4]) for r in rows[-125:]]
    base["score"],base["factors"],means=atr_trend(rows,(20,60,120),(5,10))
    base.update(periods=list(means),
                below=[n for n,x in means.items() if c[-1]<x],
                above=[n for n,x in means.items() if c[-1]>x])
    # Context for the message only. It never enters the score or the trigger.
    changes = [b-a for a,b in zip(c[-15:-1], c[-14:])]
    total = sum(map(abs,changes))
    average = fmean(r[5] for r in rows[-21:-1])
    order = None
    if 120 in means:
        fast,middle,slow = (means[n] for n in (20,60,120))
        order = ("정배열" if fast>middle>slow else "역배열" if fast<middle<slow else "혼조")
    base.update(close=c[-1], means={str(n):x for n,x in means.items()},
                alignment=order, volume_ratio=rows[-1][5]/average if average else None,
                rsi=100*sum(max(0,x) for x in changes)/total if total else None)
    return base


def quick_change(rows,unit):
    """Keep crash detection available before a full trend score exists."""
    n = 3 if unit=="5m" else 1
    if len(rows)<=n or min(rows[-1][4],rows[-1-n][4])<=0:
        return None
    field="change3" if unit=="5m" else "change"
    return {"t":int(rows[-1][0]), "close":float(rows[-1][4]),
            field:round(100*(rows[-1][4]/rows[-1-n][4]-1),3)}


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


def score_flow(old, ts, score, reset):
    """At most one actual observation per 24h lookback. Never fill a missing day."""
    if score is None or reset:
        return "흐름  비교 이력 대기"
    history = old.get("history", [])
    points = []
    for days in range(5, 0, -1):
        end = ts - days*86400
        sample = next((s for t,s in reversed(history) if end-86400 < t <= end), None)
        if sample is not None:
            points.append(sample)
    if points:
        return "흐름  " + " → ".join(map(str, points+[score]))
    recent = [s for t,s in history if t < ts][-5:]
    if not recent:
        return "흐름  비교 이력 대기"
    return "장중 흐름  " + " → ".join(map(str, recent+[score]))


def interpretation(kind, groups, day, up, broken):
    short, mid, long = groups
    def rising(v):
        return v is not None and v >= 60
    def falling(v):
        return v is not None and v <= 40
    if kind == "crash":
        if broken:
            return "급락과 일봉 지지선 이탈이 겹쳤어요. 장중 변동에 그치지 않고 종가에도 약세가 나타났어요."
        if falling(mid) and falling(long):
            return "중장기 하락세 속에서 낙폭이 더 커졌어요."
        if rising(long):
            return "장기 추세는 아직 상승이지만 최근 가격이 급격히 밀렸어요."
        return "가격이 급격히 밀렸어요. 이번 급락만으로 장기 방향을 판단하기는 어려워요."
    if kind in ("breakout", "recovery"):
        if (kind=="breakout" and up=={20} and day and
                {60,120}.issubset(day.get("below",[])) and falling(mid) and falling(long)):
            ratio=day.get("volume_ratio")
            volume=(f" 거래량도 20일 평균보다 {1-ratio:.0%} 적어" if ratio is not None and ratio<.99 else "")
            return ("단기 반등으로 20일선을 회복했지만 아직 60·120일선 아래예요."
                    + (volume+" 중장기 하락세가 끝났다고 보기는 일러요." if volume
                       else " 중장기 하락세는 이어지고 있어요."))
        if falling(mid) and falling(long):
            if rising(short):
                return "단기 반등은 강하지만 중장기 하락세는 이어지고 있어요. 상승 전환은 아직 불분명해요."
            return "반등 신호가 나왔지만 일봉과 장기 추세는 아직 하락 구간이에요."
        if falling(long):
            return "최근 흐름이 개선됐지만 장기 하락세를 벗어나지는 못했어요."
        if rising(mid) and rising(long):
            if falling(short):
                return "중장기 상승세는 이어지지만 단기 흐름은 아직 약해요."
            return "일봉과 장기 추세가 모두 상승 구간이라 이번 반등과 방향이 같아요."
        if rising(long) and falling(mid):
            return "장기 상승세 속에서 반등이 나왔지만 일봉 약세는 남아 있어요."
        if day and day.get("alignment")=="역배열":
            return "이평선은 아직 역배열이에요. 반등이 추세 전환으로 이어질지는 더 지켜봐야 해요."
        if mid is None or long is None:
            return "반등 신호가 나왔지만 중장기 방향을 함께 판단할 자료가 부족해요."
        return "최근 흐름이 개선됐지만 중장기 지표가 모두 상승을 가리키지는 않아요."
    if falling(mid) and falling(long):
        return ("단기 반등에도 중장기 하락세는 이어지고 있어요." if rising(short)
                else "일봉과 장기 추세가 모두 하락 구간이라 약세가 여러 주기에 걸쳐 나타나요.")
    if rising(long):
        return "장기 상승세는 유지되지만 최근 하락으로 추세가 약해졌어요."
    if falling(long):
        return "장기 하락세 속에서 최근 흐름도 약해졌어요."
    if mid is None or long is None:
        return "하락 신호가 나왔지만 중장기 방향을 함께 판단할 자료가 부족해요."
    return "최근 추세가 약해졌지만 중장기 하락 전환은 아직 뚜렷하지 않아요."


def clock(stamp):
    return datetime.fromtimestamp(stamp, KST).strftime("%m/%d %H:%M")


def current_price(entry, quote, earliest):
    if quote:
        try:
            result = quote()
            if result:
                price,stamp = result
                if isfinite(price) and price>0 and stamp>=earliest:
                    return f"💰 현재가 {money(entry,price)} · {clock(stamp)} KST"
        except Exception:
            # A timeout or malformed optional quote must never suppress an alert.
            pass
    return None


def price_line(entry, parts, quote):
    """The optional quote is display-only. A fallback always names its candle."""
    candles = [(p["t"],u,p["close"]) for u,p in parts.items()
               if p and p.get("close") and isfinite(p["close"]) and p["close"]>0]
    latest = max(candles, key=lambda x:(x[0],x[1]=="day"), default=None)
    live = current_price(entry,quote,latest[0] if latest else 0)
    if live:
        return live
    if latest:
        stamp,unit,price = latest
        return f"💰 {LABELS[unit]} 종가 {money(entry,price)} · {clock(stamp)} KST"
    return "💰 현재가 확인 불가"


def breakdown(parts):
    # Only store the inputs needed to explain the score. No OHLC or live quotes.
    return {u:[p["score"],p["periods"],p.get("factors")] for u,p in parts.items()}


def main_factor(unit, before, after):
    """Describe the largest component change in the direction of this unit's move."""
    a,b = before[2],after[2]
    if not a or not b:
        return f"{before[0]:.1f} → {after[0]:.1f}점"
    if before[1]!=after[1]:
        added = set(after[1])-set(before[1])
        if added:
            return "·".join(map(str,sorted(added)))+("일선" if unit=="day" else "선")+" 추가"
        return "이평선 구성 변경"
    labels = (("20일선 기울기","이평선 배열","60일선 대비 종가","60일선 기울기")
              if unit=="day" else ("이평선 대비 종가","이평선 배열","이평선 기울기",
                                    "고점 대비 위치","최근 3개 봉 등락","거래량 효과"))
    if len(a)!=len(b) or len(b)!=len(labels):
        return f"{before[0]:.1f} → {after[0]:.1f}점"
    sign = 1 if after[0]>before[0] else -1
    diff,index = max(((y-x)*sign,i) for i,(x,y) in enumerate(zip(a,b)))
    if diff<=0:
        return f"{before[0]:.1f} → {after[0]:.1f}점"
    return labels[index]+(" 점수↑" if sign>0 else " 점수↓")


def explain_delta(before, after, weights, delta):
    """Attribute the unrounded composite move using the exact comparison snapshot."""
    if not before:
        return ["기준 시점의 세부 이력이 없어요."] if delta else []
    w = dict(zip(UNITS,weights))
    total = sum(w[u] for u in after)
    base = sum(w[u]*v[0] for u,v in before.items())/sum(w[u] for u in before)
    changes = []
    for u in UNITS:
        if u in before and u in after:
            points = (after[u][0]-before[u][0])*w[u]/total
            if abs(points)<.05:
                continue
            why = main_factor(u,before[u],after[u])
        elif u in after or u in before:
            # Relative to the old mean, so changing denominators do not create
            # fictitious moves for unchanged units when coverage changes.
            added = u in after
            points = ((after if added else before)[u][0]-base)*w[u]/total*(1 if added else -1)
            why = "새로 반영" if added else "집계 제외"
        else:
            continue
        if abs(points)>=.05:
            changes.append((points,f"{LABELS[u]} {points:+.1f}점 · {why}"))
    if not changes:
        return ["소폭 변동이 반올림에 반영됐어요."] if delta else []
    changes.sort(key=lambda pair: -abs(pair[0]))
    # Include the leading driver in the direction of the total even for mixed moves.
    if delta and changes[0][0]*delta<0:
        match=next((pair for pair in changes if pair[0]*delta>0),None)
        if match:
            changes.remove(match)
            changes.insert(0,match)
    return ["• "+line for points,line in changes[:2] if abs(points)>=.1*abs(changes[0][0])]


def alert_text(entry, tag, kind, reasons, trend, flow, groups, day, up, broken, price, drivers):
    lines=[f"{tag} {symbol(entry)} | {TITLES[kind]}",price,trend,*drivers,flow,describe(groups),
           "", "📌 "+" · ".join(reasons)]
    if day and "close" in day:
        levels = sorted(up|broken)
        if levels or (kind=="crash" and any(x.startswith("일봉 ") for x in reasons)):
            prices = [] if price.startswith("💰 일봉 종가") else ["종가  "+money(entry,day["close"])]
            if len(levels)==1 and str(levels[0]) in day.get("means",{}):
                n=levels[0]
                prices.append(f"{n}일선 "+money(entry,day["means"][str(n)]))
            if prices:
                lines.append(" · ".join(prices))
        context=[day["alignment"]] if day.get("alignment") else []
        if day.get("volume_ratio") is not None:
            context.append(f"거래량 {day['volume_ratio']:.2f}배")
        if day.get("rsi") is not None:
            context.append(heat_line(day["rsi"]).replace("🌡 ",""))
        if context:
            lines.append("일봉  "+" · ".join(context))
    lines.extend(["","💡 "+interpretation(kind,groups,day,up,broken)])
    return "\n".join(lines)


def advance(entry, parts, old, ts, send, quote=None):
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
    prior = next((x for x in reversed(history) if x[0]<=ts-86400),None)
    ref_ts,ref = prior or (history[0] if history else (ts,score))
    delta = score-ref if score is not None else 0
    # Keep only the reference and newer samples. The 5-day flow stays compact.
    samples = [] if reset else [x for x in old.get("breakdowns",[]) if x[0]>=ref_ts]
    before = samples[0][1] if samples and samples[0][0]==ref_ts else None
    if not reset and before is None and old.get("ts")==ref_ts and previous:
        before = breakdown(previous)
    if score is not None and (not history or ts-history[-1][0]>=900):
        history.append([ts,score])
        samples.append([ts,breakdown(used)])
    floor = score if reset or score is None else min(old["floor"],score)
    last = old.get("last",{})
    current = dict(ts=ts,score=score,delta=delta,groups=groups,parts=used,
                   history=history,breakdowns=samples,signature=signature,crashes=crashes,last=last,floor=floor)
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
    drivers=[]
    trend="📊 추세 계산 대기" if score is None else f"📊 추세 {score}점"
    if not reset and score is not None:
        change = ("▲" if delta>0 else "▼")+str(abs(delta)) if delta else "보합"
        trend=f"📊 추세 {ref} → {score}점 ({change})"
        drivers=explain_delta(before,breakdown(used),weights,delta)
        prefix="주요 변동 · " if drivers and drivers[0].startswith("•") else ""
        drivers.insert(0,f"{prefix}{clock(ref_ts)} 대비")
    flow = score_flow(old,ts,score,reset)
    text = alert_text(entry,tag,kind,reasons,trend,flow,groups,day,
                      up if "breakout" in kinds else set(),broken,price_line(entry,parts,quote),drivers)
    if not send(text,silent=all(modes[k]=="silent" for k in kinds)):
        raise RuntimeError("telegram send failed")
    return current,1
