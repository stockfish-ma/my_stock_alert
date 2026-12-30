"""Replay the live trend engine on real closed bars of the last weeks.

Read-only: no saved state, no brokerage login. Korean prices come from Yahoo.
Without --send nothing is delivered; with --send exactly the named alert is.
"""
import argparse
from bisect import bisect_right
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import alert_bot_daily as daily
import alert_bot_intraday as bot
import trend_feed as feed
from trend_engine import UNITS, advance, config, measure, profiles, quick_change

UTC = timezone.utc
KST = timezone(timedelta(hours=9))
FAST, SLOW = UNITS[:4], UNITS[4:]


def slow_frames(market, code, now, days):
    out = {}
    for unit, need in (("day", 130 + days + 10), ("week", 140), ("month", 134)):
        if market == "crypto":
            frame = daily.upbit_fetch(code, unit, need, now - timedelta(seconds=90))
        else:
            for ticker in ([code + ".KS", code + ".KQ"] if market == "kr" else [code]):
                frame = daily.yf_fetch(ticker, unit, need)
                if not frame.empty:
                    break
        if frame.empty:
            raise RuntimeError(f"no {unit} history")
        out[unit] = frame
    return out


def slow_part(frame, unit, target, end):
    past = frame[[feed.period(ix.date(), unit) <= target for ix in frame.index]]
    return feed.closed_measure(past, unit, target, end)


def fast_rows(api, market, code, now, cal, days):
    if market == "kr":
        return {}  # The live bot starts its Korean intraday store from scratch, too.
    out = {}
    for unit in FAST:
        if market == "crypto":
            out[unit] = api.crypto(code, unit, days * 1440 // bot.UNITS[unit] + 140, now)
        else:
            out[unit] = api.us(code, unit, 1500 if unit == "hour" else 5000, now, cal)
    return out


def steps(market, cal, now, days):
    """One check two minutes after each closed 5-minute bar (Korea: after the close)."""
    if market == "crypto":
        t = int((now - timedelta(days=days)).timestamp()) // 300 * 300
        while t + 120 <= now.timestamp():
            yield datetime.fromtimestamp(t + 120, UTC), None
            t += 300
        return
    first = (now - timedelta(days=days)).date()
    for n in range(days + 2):
        session = bot.get_session(cal, first + timedelta(days=n))
        if not session:
            continue
        op, cl = (int(x.timestamp()) for x in session)
        for t in ([cl] if market == "kr" else range(op + 300, cl + 1, 300)):
            if t + 120 <= now.timestamp():
                yield datetime.fromtimestamp(t + 120, UTC), session


def load(entry, api, now, cal, days):
    market, code = entry["market"], entry["code"]
    return slow_frames(market, code, now, days), fast_rows(api, market, code, now, cal, days)


def replay(entry, data, now, cal, days, advance=advance):
    market, code = entry["market"], entry["code"]
    config(entry)
    frames, fast = data
    ends = {u: [r[0] for r in rows] for u, rows in fast.items()}
    parts, checked, state, cursors, alerts, count = {}, {}, {}, None, [], 0
    for at, session in steps(market, cal, now, days):
        for unit, (target, end) in feed.closed_periods(at, market, cal).items():
            if checked.get(unit) == end:
                continue
            try:
                parts[unit] = slow_part(frames[unit], unit, target, end)
                checked[unit] = end
            except ValueError:
                pass  # Same as live: keep the previous bar until the new one exists.
        for unit in fast:
            end = bot.expected_close(at, unit, session)
            i = bisect_right(ends[unit], end or 0)
            if not end or checked.get(unit) == end or not i or ends[unit][i-1] != end:
                continue
            rows = fast[unit][max(0, i-132):i]
            result = measure(rows)
            parts[unit] = result or (quick_change(rows, unit) if unit == "5m" else None)
            checked[unit] = end
        live = {u: parts[u] for u in UNITS if parts.get(u)}
        seen = {u: p["t"] for u, p in live.items()}
        if not live or seen == cursors:
            continue
        ts = int(at.timestamp())

        def collect(text, silent=False):
            alerts.append(dict(id=f"{market}:{code}@{ts}", ts=ts, text=text, silent=silent))
            return True

        state, _ = advance(entry, live, state, ts, collect)
        cursors = seen
        count += 1
    return alerts, state, count


def lower_repeat_limited():
    """What if a weaker repeat also waited 24 hours, as an equal one already does?"""
    import types
    import trend_engine
    source = Path(trend_engine.__file__).read_text(encoding="utf-8")
    condition = 'rank==last["rank"] and'
    assert source.count(condition) == 1
    module = types.ModuleType("trend_engine_variant")
    exec(compile(source.replace(condition, ""), "variant", "exec"), module.__dict__)
    return module.advance


def old_rule_events(watch, entry, frame, cal, now, days):
    """Crossings that the archived one-line daily rules would have reported."""
    from alert_rules import ma_event
    same = [e for e in watch if e.get("archived") and e["market"] == entry["market"] and e["code"] == entry["code"]]
    out = []
    for at, _ in steps("kr" if entry["market"] == "us" else entry["market"], cal, now, days):
        if entry["market"] == "crypto" and at.strftime("%H%M") != "0002":
            continue
        target, end = feed.closed_periods(at, entry["market"], cal)["day"]
        past = frame[[ix.date() <= target for ix in frame.index]]
        if past.index[-1].date() != target:
            continue
        for e in same:
            event = ma_event(e, past)
            if event:
                out.append((int(at.timestamp()), e["ma_period"], event.signal))
    return out


def stamp(ts):
    return datetime.fromtimestamp(ts, KST).strftime("%m/%d %H:%M")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--now", help="fixed ISO time, to reproduce a preview")
    parser.add_argument("--send", nargs="*", default=[], help="alert ids shown by a preview")
    parser.add_argument("--analyse", action="store_true", help="compare with old rules and a stricter limit")
    args = parser.parse_args()
    import exchange_calendars as xc
    now = datetime.fromisoformat(args.now) if args.now else bot.now_utc()
    watch = bot.load_watchlist()
    variant = lower_repeat_limited() if args.analyse else None
    api = bot.MarketData(bot.empty_state())
    calendars = {"kr": xc.get_calendar("XKRX"), "us": xc.get_calendar("XNYS"), "crypto": None}
    found, failed = [], []
    for entry in profiles(watch):
        cal = calendars[entry["market"]]
        key = entry["market"] + ":" + entry["code"]
        try:
            data = load(entry, api, now, cal, args.days)
            alerts, state, count = replay(entry, data, now, cal, args.days)
            if args.analyse:
                fewer, _, _ = replay(entry, data, now, cal, args.days, variant)
                loud = [sum(not a["silent"] for a in x) for x in (alerts, fewer)]
                print(f"-- {key} 반복 제한 비교: {len(alerts)}건(소리 {loud[0]}) -> {len(fewer)}건(소리 {loud[1]})")
                told = {}
                for a in alerts:
                    told[a["ts"]] = a["text"].splitlines()[-1]
                for ts, line, signal in old_rule_events(watch, entry, data[0]["day"], cal, now, args.days):
                    word = "상향 돌파" if "상향" in signal else "하향 이탈"
                    note = told.get(ts, "")
                    hit = any(word in part and str(line) in part.replace("일선", "·").split(word)[0].split("·")
                              for part in note.replace("💡 ", "").split(" · "))
                    print(f"   기존 규칙 {stamp(ts)} {line}일선 {signal} -> {'새 엔진도 알림' if hit else '새 엔진은 알림 없음'}")
        except Exception as exc:
            failed.append(key)
            print(f"== {key} 재현 실패 {type(exc).__name__}: {str(exc)[:120]}")
            continue
        found += alerts
        kinds = Counter(a["text"].splitlines()[0].split("| ")[-1] for a in alerts)
        print(f"== {key} 검사 {count}회 · 알림 {len(alerts)}건 {dict(kinds)} · 현재 {state['score']}점 "
              f"{state['groups']}")
    found.sort(key=lambda a: a["ts"])
    print("\n######## 최근 알림")
    for a in found[-14:]:
        print(f"\n[{a['id']}] {stamp(a['ts'])} KST {'무음' if a['silent'] else '소리'}\n{a['text']}")
    print("\n######## 시간순 목록")
    for a in found:
        lines = a["text"].splitlines()
        print(stamp(a["ts"]), "무음" if a["silent"] else "소리", lines[0], "|", lines[-1])
    if failed:
        print("\n실패:", failed)
    chosen = []
    for wanted in dict.fromkeys(args.send):
        match = [a for a in found if a["id"] == wanted]
        if len(match) != 1:
            raise SystemExit(f"찾을 수 없는 알림: {wanted}")  # Nothing has been sent yet.
        chosen += match
    for a in chosen:
        text = a["text"] + f"\n🔁 다시 보기 · 실제 시세로 재현한 {stamp(a['ts'])} 신호"
        if not api.send(text, silent=a["silent"]):
            raise SystemExit("텔레그램 발송 실패")
        print(f"\n발송 완료 [{a['id']}] {'무음' if a['silent'] else '소리'}\n{text}")


if __name__ == "__main__":
    main()
