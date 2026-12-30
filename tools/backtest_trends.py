"""Compare daily components using a local OHLCV CSV with pre-2010 warmup."""
import argparse
from pathlib import Path
import sys

import numpy as np
import pandas as pd

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from trend_engine import advance, daily_measure, measure, combine, PRESETS


def resample(d, freq):
    # Labels are the actual last session. Do not project a Friday close backwards.
    g = d.groupby(d.index.to_period(freq))
    x = g.agg(dict(open="first",high="max",low="min",close="last",volume="sum"))
    return x.set_axis(g.tail(1).index)


def medium(d, periods, lags):
    """Independent vectorized reference, range -100 to +100."""
    c = d.close
    a,b,z = (c.rolling(n).mean() for n in periods)
    tr = np.maximum(d.high,c.shift())-np.minimum(d.low,c.shift())
    v = tr.shift().rolling(14).mean().replace(0,np.nan)
    t = np.tanh
    return (15*t((a-b)/(2*v))+10*t((a-z)/(2*v))+15*t((b-z)/(2*v))
            +25*t(b.diff(lags[1])/v)+20*t((c-b)/(2*v))+15*t(a.diff(lags[0])/v))


def snapshots(d):
    rows=[]
    for r in d.itertuples():
        rows.append([int(r.Index.timestamp()),r.open,r.high,r.low,r.close,r.volume])
        yield measure(rows)


def series(d, profile="stock"):
    w,m = resample(d,"W-SUN" if profile=="crypto" else "W-FRI"),resample(d,"M")
    daily = medium(d,(20,60,120),(5,10))
    a,b,c=(.15,.35,.50) if profile=="index" else (.30,.50,.20)
    previous = (a*daily+b*medium(w,(4,12,26),(1,2)).reindex(d.index).ffill()
                +c*medium(m,(6,10,12),(1,2)).reindex(d.index).ffill())
    periods = dict(day=d,week=w,month=m)
    parts = {k:dict(zip(f.index,snapshots(f))) for k,f in periods.items()}
    state={}
    daily_rows=[]
    for r in d.itertuples():
        dt=r.Index
        daily_rows.append([int(dt.timestamp()),r.open,r.high,r.low,r.close,r.volume])
        for k,s in parts.items():
            if dt in s:
                state[k]=s[dt]
        score = combine(state,PRESETS[profile])[0]
        hybrid = dict(state)
        hybrid["day"]=daily_measure(daily_rows)
        if pd.notna(daily[dt]):
            # Require agreement with the independent signed reference before rounding.
            assert abs(hybrid["day"]["score"]-(50+float(daily[dt])/2))<=.00501
        yield dt,hybrid,[score,combine(hybrid,PRESETS[profile])[0],previous[dt]]


def replay(d, profile, start):
    gap=d.close-d.close.rolling(120).mean()
    events=gap[(gap.shift()<0)&(gap>=0)].loc[start:]
    detected=set()
    scores=[]
    state={}
    e=dict(code="TEST",profile=profile)
    for dt,parts,value in series(d,profile):
        scores.append(value)
        if not parts["day"]:
            continue
        def send(text,silent=False):
            if "120일선 상향 돌파" in text and dt>=pd.Timestamp(start):
                detected.add(dt)
            return True
        state,_=advance(e,parts,state,int(dt.timestamp()),send)
        assert value[1]==state["score"]
    assert detected==set(events.index), (set(events.index)-detected,detected-set(events.index))
    print("120-day upcross",len(detected),"/",len(events))
    return pd.DataFrame(scores,index=d.index,columns=["base","hybrid","medium"])


def stats(d, signal, start, fee):
    # Compute target at close t, trade at the next open, mark to each close.
    prev=signal.shift().loc[start:]
    assert not prev.isna().any()
    position=prev.to_numpy().astype(int)
    o,c=d.open.loc[start:].to_numpy(),d.close.loc[start:].to_numpy()
    cost=fee/20000
    wealth=1.
    path=[wealth]
    held=0
    for i,target in enumerate(position):
        if held:
            wealth*=o[i]/c[i-1]
        if target!=held:
            wealth*=1-cost if held else 1/(1+cost)
        if target:
            wealth*=c[i]/o[i]
        held=target
        path.append(wealth)
    if held:
        path[-1]*=1-cost
    years=(prev.index[-1]-prev.index[0]).days/365.2425
    return round(float(path[-1]**(1/years)-1)*100,1),round(float((path/np.maximum.accumulate(path)-1).min())*100,1)


def read(path):
    d=pd.read_csv(path,index_col="date",parse_dates=True).sort_index()
    d=d[(d.open>0)&(d.close>0)].loc[:"2026-12-30"]
    assert d.index.is_unique and not d.isna().any().any()
    return d


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("csv",nargs="+",type=Path)
    parser.add_argument("--start",default="2010")
    parser.add_argument("--fee",type=float,default=25,help="Round-trip cost in basis points")
    args=parser.parse_args()
    for path in args.csv:
        d=read(path)
        profile="index" if path.stem=="QQQ" else "crypto" if path.stem=="KRW-BTC" else "stock"
        values=replay(d,profile,args.start)
        print(path.stem,len(d.loc[args.start:]),d.index[-1].date())
        for name,cut in [("base",60),("base",50),("medium",20),("hybrid",60),("hybrid",50)]:
            x=values[name]
            signal=(x>=cut).where(x.notna())
            print(name,cut,stats(d,signal,args.start,args.fee))
