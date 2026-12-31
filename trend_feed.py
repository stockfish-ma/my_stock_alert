"""Data adapters for trend profiles. Cache finished scores, never live prices."""
from datetime import datetime, timedelta, timezone
import re
import time
from zoneinfo import ZoneInfo

from trend_engine import DAILY_MODEL, UNITS, advance, config, daily_measure, measure, quick_change

UTC = timezone.utc
ZONES = {"kr": ZoneInfo("Asia/Seoul"), "us": ZoneInfo("America/New_York"), "crypto": UTC}
PATTERN = {"kr": r"[0-9A-Z]{6}", "us": r"[A-Z0-9][A-Z0-9.-]{0,14}",
           "crypto":r"(KRW|BTC|USDT)-[A-Z0-9]{1,20}"}


def period(date, unit):
    if unit == "week":
        return date - timedelta(days=date.weekday())
    return date.replace(day=1) if unit == "month" else date


def closed_periods(now, market, cal):
    """Return last fully closed period labels and actual session close timestamps."""
    cutoff = (now-timedelta(seconds=90)).astimezone(ZONES[market])
    if market == "crypto":
        end = cutoff.replace(hour=0,minute=0,second=0,microsecond=0)
        out = {}
        for unit in UNITS[4:]:
            stop = end.replace(day=1) if unit=="month" else (
                end-timedelta(days=end.weekday()) if unit=="week" else end)
            out[unit] = (period((stop-timedelta(days=1)).date(),unit),int(stop.timestamp()))
        return out
    import pandas as pd
    latest = cal.date_to_session(pd.Timestamp(cutoff.date()),direction="previous")
    if cal.session_close(latest)>cutoff:
        latest = cal.previous_session(latest)
    out = {}
    for unit in UNITS[4:]:
        session = latest
        if period(cal.next_session(latest).date(),unit) == period(latest.date(),unit):
            session = cal.date_to_session(pd.Timestamp(period(latest.date(),unit))-pd.Timedelta(days=1),
                                          direction="previous")
        out[unit] = (period(session.date(),unit),int(cal.session_close(session).timestamp()))
    return out


def closed_measure(frame, unit, target, end):
    # Vendors use start OR end labels. Match the week/month, not the exact day.
    rows = {}
    for ix,row in frame.dropna().sort_index().tail(140).iterrows():
        key = period(ix.date(),unit)
        if key<=target:
            rows[key] = [key.toordinal(),*(float(row[k]) for k in ("open","high","low","close","volume"))]
    if target not in rows:
        raise ValueError("latest candle not available")
    series = list(rows.values())
    if unit=="day":
        result = daily_measure(series) or quick_change(series,"day")
    else:
        result = measure(series)
    if result:
        result["t"] = end
    return result


def slow(api, market, code, unit, target, end, now):
    import alert_bot_daily as daily
    if market=="crypto":
        df = daily.upbit_fetch(code,unit,130,now-timedelta(seconds=90))
        return closed_measure(df,unit,target,end)
    if market=="kr":
        try:
            time.sleep(.56)
            df = daily.kis_fetch_period(api.get_token(),code,{"day":"D","week":"W","month":"M"}[unit],130)
            return closed_measure(df,unit,target,end)
        except Exception:
            pass
    for ticker in ([code+".KS",code+".KQ"] if market=="kr" else [code]):
        frame = daily.yf_fetch(ticker,unit,130)
        if not frame.empty:
            return closed_measure(frame,unit,target,end)
    raise ValueError("missing history")


def korean_bars(api, state, code, session, now, worker):
    day = session[0].astimezone(ZONES["kr"]).date().isoformat()
    old = state["kr_today"].get(code,{})
    minutes = api.kr_minutes(code,session,now,old["rows"] if old.get("day")==day else [])
    state["kr_today"][code] = dict(day=day,rows=minutes)
    store = state["kr_history"].setdefault(code,{})
    for u in UNITS[:4]:
        prior = [r for r in store.get(u,[]) if r[0]<session[0].timestamp()]
        store[u] = worker.merge_records(prior,worker.aggregate_kr(minutes,u,session,now),limit=500)
    return store


def scan(entries, api, state, now, worker):
    """Share the intraday worker's cache, market helpers and Telegram client."""
    import exchange_calendars as xc
    ts = int(now.timestamp())
    data = state.setdefault("trend",{})
    keys = {e["market"]+":"+e["code"] for e in entries}
    for k in set(data)-keys:
        del data[k]
    totals = errors = 0
    markets = {}
    seen = set()
    for e in entries:
        m,code = e["market"],e["code"]
        key = m+":"+code
        if key in seen:
            continue
        seen.add(key)
        try:
            weights,modes = config(e)
            extra = {"5m","day"} if modes["crash"]!="off" else set()
            if modes["breakout"]!="off":
                extra.add("day")
            if not re.fullmatch(PATTERN[m],code):
                raise ValueError("bad ticker")
            if m not in markets:
                cal = None if m=="crypto" else xc.get_calendar("XKRX" if m=="kr" else "XNYS")
                session = worker.active_session(cal,m,now) if cal else None
                markets[m] = cal, session, closed_periods(now,m,cal)
            cal,session,targets = markets[m]
            cache = data.setdefault(key,dict(bars={}, checked={}, signal={}))
            parts,checked = cache["bars"],cache["checked"]
            old = cache["signal"]
            missing = []
            for i,u in enumerate(UNITS[4:],4):
                if not weights[i] and u not in extra:
                    continue
                target,end = targets[u]
                if checked.get(u)==end and (u!="day" or
                        (cache.get("model")==DAILY_MODEL and cache.get("context_version")==1)):
                    continue
                try:
                    item = slow(api,m,code,u,target,end,now)
                    parts[u],checked[u] = item,end
                    if u=="day":
                        cache["model"]=DAILY_MODEL
                        cache["context_version"]=1
                except Exception as exc:
                    worker.log(f"{key} {u} 확정봉 대기 ({type(exc).__name__})")
                    missing.append(u)
            kr = None
            if m=="crypto" or session:
                for i,u in enumerate(UNITS[:4]):
                    if not weights[i] and u not in extra:
                        continue
                    end = worker.expected_close(now,u,session)
                    if not end or checked.get(u)==end:
                        continue
                    try:
                        if m=="kr":
                            if kr is None:
                                kr = korean_bars(api,state,code,session,now,worker)
                            bars = kr[u]
                        elif m=="crypto":
                            bars = api.crypto(code,u,132,now)
                            time.sleep(.13)
                        else:
                            bars = api.us(code,u,132,now,cal)
                        if not bars or bars[-1][0]!=end:
                            raise ValueError("stale bar")
                        result=measure(bars)
                        if u=="5m" and not result:
                            result=quick_change(bars,u)
                        parts[u],checked[u] = result,end
                    except Exception as exc:
                        worker.log(f"{key} {u} 마감 시세 대기 ({type(exc).__name__})")
                        missing.append(u)
            # Never interpret a failed request as a zero score or a change in weights.
            if missing:
                errors += 1
            monitored={u:parts[u] for u,w in zip(UNITS,weights) if parts.get(u) and
                       (w or u in extra)}
            if not monitored:
                worker.log(f"{key} 봉 이력 축적 중")
                continue
            latest=max(p["t"] for p in monitored.values())
            # Compare every cursor, including zero-weight and warmup crash inputs.
            cursors={u:p["t"] for u,p in monitored.items()}
            if (old and old.get("cursors")==cursors and
                    old.get("model")==cache.get("model") and
                    old["signature"][:2]==[e["profile"],weights]):
                cache["missing"]=missing
                continue
            updated,sent = advance(e,monitored,old,ts,api.send)
            updated.update(asof=latest,cursors=cursors,model=cache.get("model"))
            cache.update(signal=updated,missing=missing)
            totals += sent
            worker.log(f"{key} 추세 {updated['score']}점 · {len(updated['parts'])}개 주기 · "
                       + ("첫 기준 저장" if not old and not sent else f"발송 {sent}건"))
        except Exception as exc:
            worker.log(f"{key} 추세 검사 실패 ({type(exc).__name__})")
            errors += 1
        finally:
            worker.save_state(state)
    return totals,errors
