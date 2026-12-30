"""Scheduled intraday alert worker. Public repository: credentials only via env.

Runs once, evaluates only closed bars, persists non-secret state to Actions cache.
KIS access tokens are encrypted locally under a key derived from the app secret.
The existing daily/news workflows remain untouched.
"""
from __future__ import annotations

import argparse
from trend_engine import profiles
from alert_rules import (
    minimum_bars, ma_event, trend, ma_messages, explain_signal, telegram_payload,
    caption, symbol, money, indicator_context, TREND_HISTORY,
)
import base64
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import sys
import time
from zoneinfo import ZoneInfo

UTC = timezone.utc
KST = ZoneInfo("Asia/Seoul")
ET = ZoneInfo("America/New_York")
UNITS = {"5m": 5, "15m": 15, "30m": 30, "hour": 60}
LABELS = {"5m": "5분봉", "15m": "15분봉", "30m": "30분봉", "hour": "시간봉"}
STATE_PATH = Path(".intraday_state/state.json")
WATCHLIST_PATH = Path("watchlist.json")
MAX_HISTORY = 1500
MAX_PERIOD = 500
GRACE = 90  # seconds after nominal close before considering a bar closed
CATCHUP_HOURS = 3


def log(message):
    print(f"[{datetime.now(KST):%m-%d %H:%M:%S}] {message}", flush=True)


def now_utc():
    return datetime.now(UTC)


def epoch(dt):
    return int(dt.timestamp())


def load_watchlist(path=WATCHLIST_PATH):
    obj = json.loads(path.read_text(encoding="utf-8-sig"))
    if isinstance(obj, dict):
        obj = obj.get("watchlist")
    if not isinstance(obj, list):
        raise ValueError("watchlist.json: list expected")
    return [e for e in obj if isinstance(e, dict)]


def intraday_entries(watchlist):
    return [e for e in watchlist if e.get("ma_unit") in UNITS
            and e.get("market", "kr") in ("kr", "us", "crypto")
            and e.get("enabled", True) and e.get("code")]


def market_preflight(market, now):
    if market == "crypto":
        return True
    local = now.astimezone(KST if market == "kr" else ET)
    minute = local.hour * 60 + local.minute
    # Broad window, precise exchange calendar used by worker. Allows special hours.
    return local.weekday() < 5 and (
        8 * 60 + 50 <= minute <= 17 * 60 + 15 if market == "kr"
        else 9 * 60 + 20 <= minute <= 16 * 60 + 45)


def preflight():
    watch = load_watchlist()
    entries = intraday_entries(watch)
    combined = profiles(watch)
    now = now_utc()
    active = bool(combined) or any(market_preflight(e.get("market", "kr"), now) for e in entries)
    dest = os.getenv("GITHUB_OUTPUT")
    if dest:
        with open(dest, "a", encoding="utf-8") as out:
            out.write(f"active={str(active).lower()}\n")
    summary = f"등록 조건 {len(entries)+len(combined)}개 · " + ("검사 대상 있음" if active else "검사 대상 없음 또는 장외")
    log(summary)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
            print(summary, file=out)


def empty_state():
    return {"version": 1, "watermarks": {}, "kr_history": {}, "kr_today": {},
            "encrypted_kis_token": ""}


def load_state(path=STATE_PATH):
    if not path.exists():
        return empty_state()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("version") != 1:
            raise ValueError("state version")
        for k, v in empty_state().items():
            data.setdefault(k, v)
        if not all(isinstance(data[k], dict) for k in ("watermarks", "kr_history", "kr_today")):
            raise ValueError("state format")
        return data
    except (ValueError, OSError, AttributeError, TypeError):
        log("저장된 검사 상태 복원 실패: 첫 검사 기준을 다시 설정합니다.")
        return empty_state()


def save_state(data, path=STATE_PATH):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    tmp.replace(path)


def entry_params(e):
    strategy = e.get("strategy") or ("cross" if e.get("ma_long_period") else "ma")
    def integer(name, default):
        v = e.get(name, default)
        if isinstance(v, bool) or float(v) != int(v) or not 2 <= int(v) <= MAX_PERIOD:
            raise ValueError(f"invalid {name} (2-{MAX_PERIOD})")
        return int(v)
    if strategy == "ma":
        return strategy, (integer("ma_period", 20),)
    if strategy == "cross":
        a, b = integer("ma_period", 5), integer("ma_long_period", 20)
        if a >= b:
            raise ValueError("short period must be smaller than long")
        return strategy, (a, b)
    if strategy == "macd":
        a, b, c = integer("macd_fast", 12), integer("macd_slow", 26), integer("macd_signal", 9)
        if a >= b:
            raise ValueError("MACD fast must be smaller than slow")
        return strategy, (a, b, c)
    if strategy == "bb":
        a = integer("bb_period", 20)
        b = float(e.get("bb_std", 2))
        if not math.isfinite(b) or not 0 < b <= 10:
            raise ValueError("invalid bb_std")
        return strategy, (a, b)
    raise ValueError(f"unsupported strategy: {strategy}")


def entry_key(e, strategy, params):
    value = [e.get("market", "kr"), str(e["code"]).upper(), e["ma_unit"], strategy, params]
    return hashlib.sha256(json.dumps(value, separators=(",", ":")).encode()).hexdigest()


def history_needed(strategy, params):
    if strategy == "macd":
        return min(MAX_HISTORY, max(100, params[1] * 3 + params[2]))
    return int(params[1] if strategy == "cross" else params[0]) + 1


def get_session(cal, date):
    import pandas as pd
    label = pd.Timestamp(date.isoformat())
    if not cal.is_session(label):
        return None
    return (cal.session_open(label).to_pydatetime().astimezone(UTC),
            cal.session_close(label).to_pydatetime().astimezone(UTC))


def active_session(cal, market, now):
    local_date = now.astimezone(KST if market == "kr" else ET).date()
    session = get_session(cal, local_date)
    if session and session[0] < now <= session[1] + timedelta(minutes=45):
        return session
    return None


def expected_close(now, unit, session=None):
    cutoff = now - timedelta(seconds=GRACE)
    step = UNITS[unit] * 60
    if session is None:
        return epoch(cutoff) // step * step
    op, cl = session
    if cutoff >= cl:
        return epoch(cl)
    completed = (epoch(cutoff) - epoch(op)) // step
    return epoch(op) + completed * step if completed > 0 else None


def merge_records(old, new, limit=MAX_HISTORY):
    rows = {int(row[0]): row for row in old}
    rows.update({int(row[0]): row for row in new})
    return [rows[k] for k in sorted(rows)[-limit:]]


def aggregate_kr(minutes, unit, session, now):
    """Minute observations -> regular-session bars indexed by actual closing time."""
    start, end = map(epoch, session)
    cutoff = epoch(now) - GRACE
    step = UNITS[unit] * 60
    groups = defaultdict(list)
    for row in minutes:
        t = int(row[0])
        if not start <= t <= end:
            continue
        # Include the closing auction observation in the final partial candle.
        last = min(start + ((min(t, end - 1) - start) // step + 1) * step, end)
        if last <= cutoff:
            groups[last].append(row)
    bars = []
    for last, rows in sorted(groups.items()):
        rows.sort(key=lambda r: r[0])
        bar_start = max(start, start + ((last - 1 - start) // step) * step)
        # Do not turn an old/partial snapshot into a completed candle.
        # Require a recent minute at the closing edge (or the close auction).
        auction = last == end and rows[-1][0] == end
        if rows[-1][0] < last - 60 or (not auction and rows[0][0] > bar_start + 60):
            continue
        bars.append([last, rows[0][1], max(r[2] for r in rows),
                     min(r[3] for r in rows), rows[-1][4], sum(r[5] for r in rows)])
    return bars


def price_text(value):
    return f"{float(value):,.8f}".rstrip("0").rstrip(".")


def signals(rows, strategy, params):
    """Return per-bar signal array; comparison follows existing MA conventions."""
    import pandas as pd
    df = pd.DataFrame(rows, columns=["end", "open", "high", "low", "close", "volume"])
    if df.empty:
        return df.assign(signal="", detail="")
    close = df["close"]
    def crossing(delta):
        prev = delta.shift(1)
        return (prev < 0) & (delta >= 0), (prev > 0) & (delta <= 0)
    df["signal"] = ""
    df["detail"] = ""
    if strategy == "ma":
        (p,) = params
        ma = close.rolling(p).mean()
        up, down = crossing(close - ma)
        df.loc[up, "signal"] = "🟢 상향 돌파"
        df.loc[down, "signal"] = "🔴 하향 이탈"
        df["detail"] = ma.map(lambda x: f"이평선 {p}: {price_text(x)}" if pd.notna(x) else "")
    elif strategy == "cross":
        a, b = params
        fast, slow = close.rolling(a).mean(), close.rolling(b).mean()
        delta = fast - slow
        up = (delta.shift(1) <= 0) & (delta > 0)
        down = (delta.shift(1) >= 0) & (delta < 0)
        df.loc[up, "signal"] = "🟡 골든크로스"
        df.loc[down, "signal"] = "🔵 데드크로스"
        df["detail"] = [f"단기({a}): {price_text(v)} / 장기({b}): {price_text(w)}"
                        for v, w in zip(fast, slow)]
    elif strategy == "macd":
        a, b, c = params
        macd = close.ewm(span=a, adjust=False).mean() - close.ewm(span=b, adjust=False).mean()
        line = macd.ewm(span=c, adjust=False).mean()
        hist = macd - line
        df.loc[(hist.shift(1) <= 0) & (hist > 0), "signal"] = "🟡 MACD 골든크로스"
        df.loc[(hist.shift(1) >= 0) & (hist < 0), "signal"] = "🔵 MACD 데드크로스"
        df["detail"] = [f"MACD: {v:.4g} / 시그널: {w:.4g}" for v, w in zip(macd, line)]
    elif strategy == "bb":
        p, std = params
        ma, sd = close.rolling(p).mean(), close.rolling(p).std()
        upper, lower = ma + std * sd, ma - std * sd
        # Same high/low touch rule and priority as the existing daily checker.
        top = (df.high.shift(1) < upper.shift(1)) & (df.high >= upper)
        bottom = (df.low.shift(1) > lower.shift(1)) & (df.low <= lower)
        df.loc[bottom, "signal"] = "🔵 BB 하단 터치"
        df.loc[top, "signal"] = "🔴 BB 상단 터치"
        df["detail"] = [f"상단: {price_text(v)} / 하단: {price_text(w)}" for v, w in zip(upper, lower)]
    return df


def format_message(e, strategy, params, row, frame):
    t = datetime.fromtimestamp(int(row["end"]), UTC).astimezone(KST)
    icon, signal = row["signal"].split(" ", 1)
    panel, summary = indicator_context(row["signal"], frame, e["ma_unit"])
    unit = LABELS[e["ma_unit"]]
    label = {"cross": f"{params[0]}×{params[-1]}", "macd": "MACD", "bb": "BB", "ma": "이평선"}[strategy]
    return "\n".join([f"{icon} {symbol(e)} · {unit} {signal}", panel,
                       f"종가  {money(e, row['close'])}",
                       f"{label}  {row['detail']}" if strategy == "cross" else row["detail"],
                       "💡 " + explain_signal(row["signal"]),
                       "📌 " + summary,
                       caption(e, unit, f"{t:%Y-%m-%d %H:%M} KST")])


def evaluate_ma_group(entries, rows, state, now, send):
    """Batch MA events by actual close. Never advance past an unsuccessful delivery."""
    import pandas as pd
    rows = [r for r in rows if r[0] <= epoch(now) - GRACE]
    if not rows:
        return 0
    frame = pd.DataFrame(rows, columns=["end", "open", "high", "low", "close", "volume"])
    marks = state["watermarks"]
    newest = int(rows[-1][0])
    pending = {}
    for e in entries:
        strategy, params = entry_params(e)
        key = entry_key(e, strategy, params)
        need = minimum_bars(e)
        if key not in marks or len(rows) < need:
            marks[key] = max(int(marks.get(key, 0)), newest)
            log(f"{e['code']} {e['ma_unit']} 기준 설정 · 이력 {len(rows)}/{need}")
        elif marks[key] < newest:
            pending[key] = (e, need)
    if not pending:
        return 0
    count = 0
    oldest = epoch(now - timedelta(hours=CATCHUP_HOURS))
    for idx, row in enumerate(rows):
        end = int(row[0])
        due = [key for key in pending if marks[key] < end]
        if not due:
            continue
        events = []
        if end >= oldest:
            closed = frame.iloc[:idx + 1]
            for key in due:
                e, need = pending[key]
                if idx + 1 >= need:
                    line = ma_event(e, closed)
                    if line:
                        events.append((e, line, trend(closed["close"])))
        if events:
            e = events[0][0]
            stamp = datetime.fromtimestamp(end, KST)
            for message in ma_messages(events, LABELS[e["ma_unit"]], f"{stamp:%Y-%m-%d %H:%M} KST", closed):
                if not send(message):
                    raise RuntimeError("Telegram sending failed (retry next run)")
                count += 1
        for key in due:
            marks[key] = end
    return count


def evaluate_entry(e, rows, state, now, send):
    strat, params = entry_params(e)
    if strat == "ma":
        return evaluate_ma_group([e], rows, state, now, send)
    key = entry_key(e, strat, params)
    rows = [r for r in rows if int(r[0]) <= epoch(now) - GRACE]
    marks = state["watermarks"]
    if len(rows) < history_needed(strat, params):
        if rows:
            marks[key] = max(int(marks.get(key, 0)), int(rows[-1][0]))
        log(f"{e['code']} {e['ma_unit']}: 이력 누적 {len(rows)}/{history_needed(strat, params)}")
        return 0
    latest = int(rows[-1][0])
    if key not in marks:
        # Initial state and cache-loss recovery: no stale or duplicate alert burst.
        marks[key] = latest
        log(f"{e['code']} {e['ma_unit']}: 첫 검사 기준 설정 (이후 마감봉부터 알림)")
        return 0
    if latest <= int(marks[key]):
        return 0
    df = signals(rows, strat, params)
    count = 0
    for idx, row in df.iterrows():
        stamp = int(row["end"])
        if stamp <= int(marks[key]):
            continue
        if idx >= history_needed(strat, params) - 1 and stamp >= epoch(now - timedelta(hours=CATCHUP_HOURS)) and row["signal"]:
            if not send(format_message(e, strat, params, row, df.iloc[:idx+1])):
                raise RuntimeError("Telegram sending failed (retry next run)")
            count += 1
        marks[key] = stamp
    return count


class APIError(RuntimeError):
    pass


class MarketData:
    def __init__(self, state):
        import requests
        self.requests = requests
        self.http = requests.Session()
        self.state = state
        self.kis_key = os.getenv("KIS_APPKEY", "")
        self.kis_secret = os.getenv("KIS_SECRETKEY", "")
        virtual = os.getenv("KIS_VIRTUAL", "true").strip().lower() == "true"
        self.kis_base = ("https://openapivts.koreainvestment.com:29443" if virtual
                         else "https://openapi.koreainvestment.com:9443")
        self.token = None

    def request(self, method, url, **kwargs):
        # Never print exception URLs, request headers, bodies or secret values.
        for i in range(3):
            try:
                r = self.http.request(method, url, timeout=15, **kwargs)
                if r.status_code == 429 or 500 <= r.status_code < 600:
                    if i < 2:
                        time.sleep(1.5 * (i + 1))
                        continue
                if not r.ok:
                    raise APIError(f"HTTP {r.status_code}")
                return r.json()
            except (self.requests.exceptions.RequestException, ValueError) as exc:
                if i == 2:
                    raise APIError(type(exc).__name__) from None
                time.sleep(i + 1)
        raise APIError("request retry exhausted")

    def token_cipher(self):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        key = hashlib.sha256(b"ma-intraday/kis-token/v1\0" +
                             self.kis_key.encode() + b"\0" + self.kis_secret.encode() +
                             b"\0" + self.kis_base.encode()).digest()
        return AESGCM(key)

    def get_token(self):
        if self.token:
            return self.token
        if not self.kis_key or not self.kis_secret:
            raise APIError("KIS secrets missing")
        cipher = self.token_cipher()
        saved = self.state.get("encrypted_kis_token")
        if isinstance(saved, str) and saved:
            try:
                raw = base64.b64decode(saved, validate=True)
                obj = json.loads(cipher.decrypt(raw[:12], raw[12:], b"ma-intraday-token"))
                if epoch(now_utc()) < obj["expires"]:
                    self.token = obj["token"]
                    return self.token
            except Exception:
                # Secret rotation or old cache: issue a fresh token.
                pass
        data = self.request("POST", self.kis_base + "/oauth2/tokenP",
                            json={"grant_type": "client_credentials", "appkey": self.kis_key,
                                  "appsecret": self.kis_secret})
        token = data.get("access_token")
        if not token:
            raise APIError("KIS token issuance failed")
        expires_at = epoch(now_utc()) + max(60, min(23 * 3600, int(data.get("expires_in", 86400)) - 600))
        if data.get("access_token_token_expired"):
            until = datetime.strptime(data["access_token_token_expired"], "%Y-%m-%d %H:%M:%S")
            expires_at = min(expires_at, epoch(until.replace(tzinfo=KST)) - 120)
        payload = json.dumps({"token": token, "expires": expires_at}).encode()
        nonce = os.urandom(12)
        self.state["encrypted_kis_token"] = base64.b64encode(
            nonce + cipher.encrypt(nonce, payload, b"ma-intraday-token")).decode()
        self.token = token
        return token

    def kr_minutes(self, code, session, now, old):
        token = self.get_token()
        start, end = session
        session_date = start.astimezone(KST).strftime("%Y%m%d")
        cursor = min(now, end).astimezone(KST).replace(second=0, microsecond=0)
        lower = max(epoch(start), int(old[-1][0]) - 120) if old else epoch(start)
        headers = {"content-type": "application/json; charset=utf-8",
                   "authorization": f"Bearer {token}", "appkey": self.kis_key,
                   "appsecret": self.kis_secret, "tr_id": "FHKST03010200", "custtype": "P"}
        seen = {}
        for _ in range(24):
            if epoch(cursor) < epoch(start):
                break
            data = self.request("GET", self.kis_base + "/uapi/domestic-stock/v1/quotations/inquire-time-itemchartprice",
                                headers=headers, params={
                                    "FID_ETC_CLS_CODE": "", "FID_COND_MRKT_DIV_CODE": "J",
                                    "FID_INPUT_ISCD": code, "FID_INPUT_HOUR_1": cursor.strftime("%H%M%S"),
                                    "FID_PW_DATA_INCU_YN": "N"})
            if str(data.get("rt_cd")) != "0":
                if str(data.get("msg_cd")) in ("EGW00121", "EGW00123"):
                    self.token = None
                    self.state["encrypted_kis_token"] = ""
                raise APIError("KIS quotation error " + str(data.get("msg_cd", ""))[:12])
            output = data.get("output2", [])
            times = []
            for b in output:
                if b.get("stck_bsop_date") != session_date:
                    continue
                dt = datetime.strptime(session_date + b["stck_cntg_hour"], "%Y%m%d%H%M%S").replace(tzinfo=KST)
                stamp = epoch(dt)
                if stamp < epoch(start) or stamp > epoch(end):
                    continue
                times.append(stamp)
                if stamp <= epoch(now) - GRACE:
                    seen[stamp] = [stamp, float(b["stck_oprc"]), float(b["stck_hgpr"]),
                                   float(b["stck_lwpr"]), float(b["stck_prpr"]),
                                   float(b.get("cntg_vol") or 0)]
            if not times or min(times) <= lower:
                break
            earlier = datetime.fromtimestamp(min(times), KST)
            if earlier >= cursor:
                earlier = cursor - timedelta(minutes=1)
            cursor = earlier
            time.sleep(0.55)  # conservatively pace requests for virtual investment
        else:
            raise APIError("KIS minute data pagination limit reached")
        return merge_records(old, list(seen.values()), limit=650)

    def crypto(self, code, unit, count, now):
        step = UNITS[unit] * 60
        rows = []
        before = None
        for _ in range(math.ceil(count / 200) + 2):
            params = {"market": code, "count": 200}
            if before:
                params["to"] = before
            data = self.request("GET", f"https://api.upbit.com/v1/candles/minutes/{UNITS[unit]}", params=params)
            if not data:
                break
            starts = []
            for b in data:
                t = datetime.fromisoformat(b["candle_date_time_utc"]).replace(tzinfo=UTC)
                start = epoch(t)
                starts.append(start)
                end = start + step
                if end <= epoch(now) - GRACE:
                    rows.append([end, float(b["opening_price"]), float(b["high_price"]),
                                float(b["low_price"]), float(b["trade_price"]),
                                float(b.get("candle_acc_trade_volume", 0))])
            next_before = datetime.fromtimestamp(min(starts), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            if next_before == before or len({r[0] for r in rows}) >= count or len(data) < 200:
                break
            before = next_before
            time.sleep(0.13)
        return merge_records([], rows, max(count, 2))

    def us(self, code, unit, count, now, cal):
        import yfinance as yf
        t = yf.Ticker(code)
        # Yahoo has a shorter range for sub-hour history; hourly history can reach further.
        interval = "60m" if unit == "hour" else unit
        # Limit sub-hour requests to a rolling window inside Yahoo's retention.
        days = min(720 if unit == "hour" else 59, max(10, math.ceil(count * UNITS[unit] / 390 * 1.65) + 5))
        frame = t.history(start=now - timedelta(days=days), interval=interval,
                          auto_adjust=False, prepost=False, timeout=15)
        if frame.empty or frame.index.tz is None:
            return []
        step = UNITS[unit] * 60
        sessions = {}
        out = []
        for ts, b in frame.iterrows():
            date = ts.to_pydatetime().astimezone(ET).date()
            if date not in sessions:
                sessions[date] = get_session(cal, date)
            session = sessions[date]
            if not session:
                continue
            op, cl = map(epoch, session)
            start = epoch(ts.to_pydatetime())
            if not op <= start < cl:
                continue
            end = min(start + step, cl)
            if end > epoch(now) - GRACE:
                continue
            vals = [float(b[k]) for k in ("Open", "High", "Low", "Close", "Volume")]
            if all(math.isfinite(x) for x in vals) and start % 60 == 0 and (start - op) % step == 0:
                out.append([end, *vals])
        return merge_records([], out, max(count, 2))

    def send(self, message, *, silent=False):
        token, chat = os.getenv("TELEGRAM_TOKEN", ""), os.getenv("TELEGRAM_CHAT_ID", "")
        if not token or not chat:
            raise APIError("Telegram secrets missing")
        try:
            r = self.request("POST", f"https://api.telegram.org/bot{token}/sendMessage",
                             json={**telegram_payload(chat, message), **({"disable_notification": True} if silent else {})})
            if not r.get("ok"):
                return False
            time.sleep(0.35)
            return True
        except APIError:
            return False


def run():
    now = now_utc()
    watch = load_watchlist()
    entries = intraday_entries(watch)
    combined = profiles(watch)
    if not entries and not combined:
        log("분봉·시간봉 조건 없음")
        return 0
    import exchange_calendars as xc
    state = load_state()
    api = MarketData(state)
    if not os.getenv("TELEGRAM_TOKEN") or not os.getenv("TELEGRAM_CHAT_ID"):
        raise APIError("Telegram secrets missing")
    calendars = {}
    for m, calname in (("kr", "XKRX"), ("us", "XNYS")):
        if any(e.get("market", "kr") == m for e in entries) and market_preflight(m, now):
            calendars[m] = xc.get_calendar(calname)
    sessions = {m: active_session(c, m, now) for m, c in calendars.items()}
    by_asset = defaultdict(list)
    valid_keys = set()
    errors = 0
    for e in entries:
        try:
            s, p = entry_params(e)
            k = entry_key(e, s, p)
            if k in valid_keys:
                continue
            valid_keys.add(k)
            m, code = e.get("market", "kr"), str(e["code"]).upper()
            if m == "crypto" or sessions.get(m):
                by_asset[m, code].append((e, s, p, k))
        except (ValueError, TypeError, OverflowError) as exc:
            log(f"잘못된 설정: {e.get('code', '?')} {e.get('ma_unit')} ({type(exc).__name__})")
            errors += 1
    count = 0
    # Keep state bounded and remove old settings/removed symbols.
    state["watermarks"] = {k: v for k, v in state["watermarks"].items() if k in valid_keys}
    kr_codes = {str(e["code"]).upper() for e in entries+combined if e.get("market", "kr") == "kr"}
    for key in ("kr_history", "kr_today"):
        state[key] = {k: v for k, v in state[key].items() if k in kr_codes}
    try:
        if combined:
            from trend_feed import scan
            delivered, problems = scan(combined, api, state, now, sys.modules[__name__])
            count += delivered
            errors += problems
        else:
            state.pop("trend", None)
        for (market, code), items in sorted(by_asset.items()):
            session = sessions.get(market)
            by_unit = defaultdict(list)
            for item in items:
                e, s, p, key = item
                unit = e["ma_unit"]
                end = expected_close(now, unit, session)
                if end is not None and int(state["watermarks"].get(key, 0)) < end:
                    by_unit[unit].append(item)
            if not by_unit:
                continue
            bars = {}
            try:
                if market == "kr":
                    day = session[0].astimezone(KST).strftime("%Y-%m-%d")
                    old = state["kr_today"].get(code, {})
                    minutes = api.kr_minutes(code, session, now,
                                              old.get("rows", []) if old.get("day") == day else [])
                    state["kr_today"][code] = {"day": day, "rows": minutes}
                    store = state["kr_history"].setdefault(code, {})
                    # Rebuild only this session and preserve earlier complete bars.
                    for unit in {it[0]["ma_unit"] for it in items}:
                        completed = aggregate_kr(minutes, unit, session, now)
                        previous = [r for r in store.get(unit, []) if int(r[0]) < epoch(session[0])]
                        bars[unit] = store[unit] = merge_records(previous, completed)
                else:
                    for unit, choices in by_unit.items():
                        signal_bars = max(max(history_needed(s, p), minimum_bars(e))
                                          for e, s, p, k in choices)
                        catchup = math.ceil(CATCHUP_HOURS * 60 / UNITS[unit])
                        needed = min(MAX_HISTORY, max(signal_bars + 40, TREND_HISTORY + catchup))
                        try:
                            bars[unit] = api.crypto(code, unit, needed, now) if market == "crypto" else api.us(code, unit, needed, now, calendars[market])
                        except Exception as exc:
                            log(f"{market}:{code} {unit} 데이터 오류: {str(exc) if isinstance(exc, APIError) else type(exc).__name__}")
                            errors += 1
                for unit, choices in by_unit.items():
                    if unit not in bars:
                        continue
                    if not bars[unit]:
                        log(f"{market}:{code} {unit}: 마감 데이터 없음")
                        errors += 1
                        continue
                    ma_rules = [e for e, s, _, _ in choices if s == "ma"]
                    if ma_rules:
                        try:
                            count += evaluate_ma_group(ma_rules, bars[unit], state, now, api.send)
                        except Exception as exc:
                            log(f"{market}:{code} {unit} 이평선 검사 오류: {type(exc).__name__}")
                            errors += 1
                    for e, s, p, key in choices:
                        if s == "ma":
                            continue
                        try:
                            count += evaluate_entry(e, bars[unit], state, now, api.send)
                        except Exception as exc:
                            log(f"{market}:{code} {unit} 검사 오류: {type(exc).__name__}")
                            errors += 1
            except Exception as exc:
                log(f"{market}:{code} 시세 오류: {str(exc) if isinstance(exc, APIError) else type(exc).__name__}")
                errors += 1
            finally:
                save_state(state)
                if market == "kr":
                    time.sleep(0.55)
    finally:
        save_state(state)
    log(f"검사 완료: 종합 {len(combined)}종목 · 개별 분봉 {len(by_asset)}종목, 알림 {count}개, 오류 {errors}개")
    return 1 if errors else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--preflight", action="store_true")
    args = parser.parse_args()
    if args.preflight:
        preflight()
    else:
        try:
            sys.exit(run())
        except Exception as error:
            log(f"실행 실패: {str(error) if isinstance(error, APIError) else type(error).__name__}")
            sys.exit(1)
