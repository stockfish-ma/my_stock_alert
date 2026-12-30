"""GitHub Actions용 헤드리스 알림봇.

용도: 일봉/주봉 신호만 검사. 한 번 실행 후 종료.
실행: python alert_bot_daily.py [kr|us|crypto]

PC 봇과의 차이:
- UI 없음 (Flet 의존성 없음)
- 텔레그램은 송신만 (양방향 명령 처리 안 함)
- 분봉/시간봉 안 씀 (장 시간 외에도 동작 가능)
- 환경변수에서 secrets 읽음 (GitHub Secrets용)
- watchlist.json만 읽고 알림 보내고 종료

워치리스트 형식은 PC 봇과 동일 (단, ma_unit은 day/week/month/price만).
"""

import os
import sys
import json
import time
import requests
import pandas as pd
from datetime import datetime, timedelta, timezone
from alert_rules import minimum_bars, ma_event, trend, ma_messages, explain_signal
from pathlib import Path

# ==================== 설정 ====================

# GitHub Secrets에서 읽음 (또는 로컬 테스트 시 환경변수)
KIS_APPKEY = os.environ.get("KIS_APPKEY", "")
KIS_SECRETKEY = os.environ.get("KIS_SECRETKEY", "")
KIS_VIRTUAL = os.environ.get("KIS_VIRTUAL", "true").lower() == "true"
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

# 마켓 (한국/미국/코인)
MARKET_KR = "kr"
MARKET_US = "us"
MARKET_CRYPTO = "crypto"
MARKET_BADGES = {MARKET_KR: "🇰🇷", MARKET_US: "🇺🇸", MARKET_CRYPTO: "₿"}

# 봉 단위 (일봉 이상만)
UNIT_DAY = "day"
UNIT_WEEK = "week"
UNIT_MONTH = "month"
UNIT_LABELS = {UNIT_DAY: "일봉", UNIT_WEEK: "주봉", UNIT_MONTH: "월봉"}

# 도메인
KIS_DOMAIN = "https://openapivts.koreainvestment.com:29443" if KIS_VIRTUAL \
    else "https://openapi.koreainvestment.com:9443"
UPBIT_DOMAIN = "https://api.upbit.com/v1"


def log(msg):
    """타임스탬프 포함 로그 출력 (GitHub Actions 콘솔 출력)"""
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


# ==================== 텔레그램 ====================

def send_telegram(message, retries=2):
    """텔레그램 메시지 발송. 실패해도 봇은 종료 안 함."""
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log("⚠️ TELEGRAM_TOKEN/CHAT_ID 없음 - 알림 건너뜀")
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    for attempt in range(retries + 1):
        try:
            r = requests.post(
                url,
                data={"chat_id": TELEGRAM_CHAT_ID, "text": message},
                timeout=20,
            )
            if r.ok:
                return True
        except Exception:
            pass
        if attempt < retries:
            time.sleep(2)
    log(f"텔레그램 전송 실패")
    return False


# ==================== KIS API ====================

def get_kis_token():
    """KIS 토큰 발급 (매번 새로)."""
    if not KIS_APPKEY or not KIS_SECRETKEY:
        return None
    r = requests.post(
        f"{KIS_DOMAIN}/oauth2/tokenP",
        json={
            "grant_type": "client_credentials",
            "appkey": KIS_APPKEY, "appsecret": KIS_SECRETKEY,
        },
        timeout=10,
    )
    r.raise_for_status()
    return r.json()["access_token"]


def kis_fetch_period(token, code, period="D", min_bars=121):
    """KIS 일/주/월봉 시세. 페이지네이션으로 min_bars 이상 받음."""
    if not token:
        return pd.DataFrame()

    # Count distinct, usable bars across KIS pages (at most 100 per page).
    rows = {}
    end = datetime.now(timezone(timedelta(hours=9))).date()
    days = {"D": 210, "W": 800, "M": 3300}[period]
    for page in range(max(5, (min_bars + 99) // 100 + 2)):
        start_date = (end - timedelta(days=days)).strftime("%Y%m%d")
        end_date = end.strftime("%Y%m%d")
        url = f"{KIS_DOMAIN}/uapi/domestic-stock/v1/quotations/inquire-daily-itemchartprice"
        headers = {
            "authorization": f"Bearer {token}",
            "appkey": KIS_APPKEY,
            "appsecret": KIS_SECRETKEY,
            "tr_id": "FHKST03010100",
        }
        params = {
            "FID_COND_MRKT_DIV_CODE": "J",
            "FID_INPUT_ISCD": code,
            "FID_INPUT_DATE_1": start_date,
            "FID_INPUT_DATE_2": end_date,
            "FID_PERIOD_DIV_CODE": period,
            "FID_ORG_ADJ_PRC": "0",
        }
        for retry in range(3):
            try:
                r = requests.get(url, headers=headers, params=params, timeout=12)
                data = r.json() if r.ok else {}
                if r.ok and str(data.get("rt_cd", "0")) == "0":
                    break
            except (requests.RequestException, ValueError):
                pass
            time.sleep(1 + retry)
        else:
            raise RuntimeError("KIS 시세 조회 실패")

        dates = []
        for it in data.get("output2") or []:
            try:
                date = datetime.strptime(it["stck_bsop_date"], "%Y%m%d").date()
                if date > end:
                    continue
                dates.append(date)
                rows[date] = [float(it[k]) for k in
                              ("stck_oprc", "stck_hgpr", "stck_lwpr", "stck_clpr", "acml_vol")]
            except (TypeError, ValueError, KeyError):
                continue
        if len(rows) >= min_bars or not dates:
            break
        end = min(dates) - timedelta(days=1)
        time.sleep(0.6)
    return price_frame(rows)


def price_frame(rows):
    df = pd.DataFrame.from_dict(rows, orient="index", columns=["open","high","low","close","volume"])
    df.index = pd.to_datetime(df.index)
    df.index.name = "date"
    return df.dropna().sort_index()


# ==================== yfinance (미국주식) ====================

def yf_fetch(ticker, period_unit="day", min_bars=70):
    """yfinance로 미국주식 봉 데이터."""
    try:
        import yfinance as yf
    except ImportError:
        log("yfinance 미설치")
        return pd.DataFrame()

    interval_map = {UNIT_DAY: "1d", UNIT_WEEK: "1wk", UNIT_MONTH: "1mo"}
    period_map = {UNIT_DAY: "2y", UNIT_WEEK: "5y", UNIT_MONTH: "10y"}
    interval = interval_map.get(period_unit, "1d")
    period = period_map.get(period_unit, "2y")
    if min_bars > {"day": 470, "week": 245, "month": 115}.get(period_unit, 470):
        period = "max"

    try:
        df = yf.download(ticker, period=period, interval=interval,
                            progress=False, auto_adjust=True)
        if df.empty:
            return pd.DataFrame()
        # MultiIndex 컬럼이면 평탄화
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = [c[0] for c in df.columns]
        df = df.rename(columns={
            "Open": "open", "High": "high", "Low": "low",
            "Close": "close", "Volume": "volume",
        })
        return df[["open", "high", "low", "close", "volume"]]
    except Exception as e:
        log(f"yfinance fetch 에러 {ticker}: {e}")
        return pd.DataFrame()


# ==================== Upbit (코인) ====================

def upbit_fetch(market_code, period_unit="day", min_bars=121, now=None):
    """Exclude the current UTC day, ISO week or month even if an API returns it."""
    period = {UNIT_DAY: "days", UNIT_WEEK: "weeks", UNIT_MONTH: "months"}[period_unit]
    cutoff = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0)
    if period_unit == UNIT_WEEK:
        cutoff -= timedelta(days=cutoff.weekday())
    elif period_unit == UNIT_MONTH:
        cutoff = cutoff.replace(day=1)
    rows = {}
    cursor = cutoff
    for _ in range((min_bars + 199) // 200 + 2):
        params = {"market": market_code, "count": min(200, min_bars - len(rows) + 1),
                  "to": cursor.strftime("%Y-%m-%dT%H:%M:%SZ")}
        r = requests.get(f"{UPBIT_DOMAIN}/candles/{period}", params=params, timeout=12)
        r.raise_for_status()
        items = r.json()
        if not isinstance(items, list):
            raise ValueError("Upbit data")
        previous = cursor
        for it in items:
            dt = datetime.fromisoformat(it["candle_date_time_utc"]).replace(tzinfo=timezone.utc)
            if dt >= previous:
                continue
            cursor = min(cursor, dt)
            # Keep the original Korean start date in the alert.
            rows[dt.astimezone(timezone(timedelta(hours=9))).replace(tzinfo=None)] = [
                float(it[k]) for k in ("opening_price", "high_price", "low_price",
                                      "trade_price", "candle_acc_trade_volume")]
        if cursor == previous or len(rows) >= min_bars:
            break
        time.sleep(0.15)
    return price_frame(rows)


# ==================== 신호 검출 ====================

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
        return 100.0
    rs = avg_gain.iloc[-1] / avg_loss.iloc[-1]
    rsi = 100 - (100 / (1 + rs))
    return float(rsi) if not pd.isna(rsi) else None


def calc_volume_ratio(df, period=20):
    """거래량 배수: 최근 거래량 / 최근 N기간 평균. 마지막 봉 기준."""
    if df.empty or len(df) < period + 1 or "volume" not in df.columns:
        return None
    cur = df["volume"].iloc[-1]
    avg = df["volume"].iloc[-period - 1:-1].mean()
    if avg <= 0 or pd.isna(avg):
        return None
    return float(cur / avg)


def calc_52w_position(df):
    """52주 위치 (0~100%). 일봉 기준 250일 사용."""
    if df.empty or len(df) < 50:
        return None
    lookback = min(250, len(df))
    recent = df.iloc[-lookback:]
    high = recent["high"].max()
    low = recent["low"].min()
    cur = df["close"].iloc[-1]
    band = high - low
    if band <= 0:
        return None
    return float((cur - low) / band * 100)


def build_extras_text(df, include_volume=True):
    """RSI/거래량배수/52주 위치 정보 텍스트 생성. 모두 없으면 빈 문자열."""
    parts = []
    rsi = calc_rsi(df, 14)
    if rsi is not None:
        parts.append(f"  • RSI(14): {rsi:.1f}")
    volr = calc_volume_ratio(df, 20)
    if include_volume and volr is not None:
        parts.append(f"  • 거래량 배수: {volr:.2f}x")
    pos = calc_52w_position(df)
    if pos is not None:
        parts.append(f"  • 최근 {min(250, len(df))}봉 위치: {pos:.1f}%")
    if not parts:
        return ""
    return "\n\n📊 부가 정보:\n" + "\n".join(parts)


def calc_macd(df, fast=12, slow=26, signal=9):
    """MACD 계산. (macd, signal, histogram) DataFrame 반환."""
    if df.empty or len(df) < slow + signal:
        return pd.DataFrame()
    ema_fast = df["close"].ewm(span=fast, adjust=False).mean()
    ema_slow = df["close"].ewm(span=slow, adjust=False).mean()
    macd = ema_fast - ema_slow
    sig = macd.ewm(span=signal, adjust=False).mean()
    hist = macd - sig
    return pd.DataFrame({"macd": macd, "signal": sig, "hist": hist}, index=df.index)


def check_breakout(df, ma_period):
    """이평선 돌파/이탈 검사."""
    if df.empty or len(df) < ma_period + 1:
        return None, None
    ma = df["close"].rolling(ma_period).mean()
    just = df.iloc[-1]
    prev = df.iloc[-2]
    just_ma = ma.iloc[-1]
    prev_ma = ma.iloc[-2]
    if pd.isna(just_ma) or pd.isna(prev_ma):
        return None, None
    if prev["close"] < prev_ma and just["close"] >= just_ma:
        return "🟢 상향 돌파", {"close": float(just["close"]), "ma": float(just_ma)}
    if prev["close"] > prev_ma and just["close"] <= just_ma:
        return "🔴 하향 이탈", {"close": float(just["close"]), "ma": float(just_ma)}
    return None, None


def check_cross(df, short_p, long_p):
    """골든/데드크로스 검사."""
    if df.empty or len(df) < long_p + 1:
        return None, None
    short_ma = df["close"].rolling(short_p).mean()
    long_ma = df["close"].rolling(long_p).mean()
    just_s, prev_s = short_ma.iloc[-1], short_ma.iloc[-2]
    just_l, prev_l = long_ma.iloc[-1], long_ma.iloc[-2]
    if any(pd.isna([just_s, prev_s, just_l, prev_l])):
        return None, None
    if prev_s <= prev_l and just_s > just_l:
        return "🟡 골든크로스", {"close": float(df["close"].iloc[-1]),
                                    "short_ma": float(just_s), "long_ma": float(just_l)}
    if prev_s >= prev_l and just_s < just_l:
        return "🔵 데드크로스", {"close": float(df["close"].iloc[-1]),
                                    "short_ma": float(just_s), "long_ma": float(just_l)}
    return None, None


def check_macd_cross(df, fast, slow, signal):
    """MACD 골든/데드크로스 검사."""
    macd_df = calc_macd(df, fast, slow, signal)
    if macd_df.empty or len(macd_df) < 2:
        return None, None
    just = macd_df.iloc[-1]
    prev = macd_df.iloc[-2]
    if any(pd.isna([just["macd"], just["signal"], prev["macd"], prev["signal"]])):
        return None, None
    bar_info = {
        "macd": float(just["macd"]),
        "signal": float(just["signal"]),
        "hist": float(just["hist"]),
        "close": float(df["close"].iloc[-1]),
    }
    if prev["macd"] <= prev["signal"] and just["macd"] > just["signal"]:
        return "🟡 MACD 골든크로스", bar_info
    if prev["macd"] >= prev["signal"] and just["macd"] < just["signal"]:
        return "🔵 MACD 데드크로스", bar_info
    return None, None


def check_bollinger(df, period=20, std_mult=2.0):
    """볼린저밴드 터치 검사."""
    if df.empty or len(df) < period + 1:
        return None, None
    middle = df["close"].rolling(period).mean()
    std = df["close"].rolling(period).std()
    upper = middle + std * std_mult
    lower = middle - std * std_mult
    just_high = df["high"].iloc[-1]
    just_low = df["low"].iloc[-1]
    just_close = df["close"].iloc[-1]
    just_upper = upper.iloc[-1]
    just_lower = lower.iloc[-1]
    just_middle = middle.iloc[-1]
    prev_high = df["high"].iloc[-2]
    prev_low = df["low"].iloc[-2]
    prev_upper = upper.iloc[-2]
    prev_lower = lower.iloc[-2]
    if any(pd.isna([just_upper, just_lower, prev_upper, prev_lower])):
        return None, None
    bar_info = {
        "close": float(just_close),
        "upper": float(just_upper), "lower": float(just_lower),
        "middle": float(just_middle),
    }
    if prev_high < prev_upper and just_high >= just_upper:
        return "🔴 BB 상단 터치", bar_info
    if prev_low > prev_lower and just_low <= just_lower:
        return "🔵 BB 하단 터치", bar_info
    return None, None


def check_price_target(df, target, direction):
    """가격 도달 알림."""
    if df.empty:
        return None, None
    just = df["close"].iloc[-1]
    prev = df["close"].iloc[-2] if len(df) > 1 else None
    if prev is None:
        return None, None
    if direction == "above" and prev < target and just >= target:
        return "💹 상향 도달", {"close": float(just), "target": float(target)}
    if direction == "below" and prev > target and just <= target:
        return "📉 하향 도달", {"close": float(just), "target": float(target)}
    return None, None


# ==================== 알림 메시지 포매팅 ====================

def format_price(market, price):
    if price is None:
        return "-"
    if market == MARKET_KR:
        return f"{int(price):,}원"
    if market == MARKET_CRYPTO:
        if price >= 1000:
            return f"{int(price):,}원"
        return f"{price:,.4f}원"
    if market == MARKET_US:
        return f"${price:,.2f}"
    return str(price)


def domestic_daily(code, token, min_bars, today=None):
    """Prefer KIS. On failure use a complete Yahoo series, never splice prices."""
    today = today or datetime.now(timezone(timedelta(hours=9))).date()
    best = pd.DataFrame()
    if token:
        try:
            best = kis_fetch_period(token, code, period="D", min_bars=min_bars)
        except Exception as exc:
            log(f"{code} KIS 조회 실패 ({type(exc).__name__})")
    if not best.empty and best.index[-1].date() != today:
        best = pd.DataFrame()
    if len(best) >= min_bars:
        return best
    for suffix in (".KS", ".KQ"):
        frame = yf_fetch(code + suffix, period_unit=UNIT_DAY, min_bars=min_bars)
        if frame.empty:
            continue
        frame = frame.dropna().sort_index()
        frame = frame[~frame.index.duplicated(keep="last")]
        if not frame.empty and frame.index[-1].date() == today and len(frame) > len(best):
            best = frame
            best.attrs["source"] = "Yahoo Finance (수정주가)"
            log(f"{code} 일봉 대체 조회 성공 · {len(best)}개 봉")
            break
    return best


def fetch_data(market, code, unit, token=None, min_bars=121):
    """마켓별 데이터 fetch."""
    if market == MARKET_KR:
        period_map = {UNIT_DAY: "D", UNIT_WEEK: "W", UNIT_MONTH: "M"}
        return kis_fetch_period(token, code, period=period_map.get(unit, "D"), min_bars=min_bars)
    if market == MARKET_US:
        return yf_fetch(code, period_unit=unit, min_bars=min_bars)
    if market == MARKET_CRYPTO:
        return upbit_fetch(code, period_unit=unit, min_bars=min_bars)
    return pd.DataFrame()


def check_entry(entry, df, market, code, name):
    """워치리스트 엔트리 1개 검사."""
    badge = MARKET_BADGES.get(market, "")
    unit = entry.get("ma_unit", UNIT_DAY)
    unit_label = UNIT_LABELS.get(unit, unit)
    strategy = entry.get("strategy")

    # 가격 알림
    if unit == "price":
        target = entry.get("price_target")
        direction = entry.get("price_direction", "above")
        if target is None:
            return None
        sig, info = check_price_target(df, target, direction)
        if not sig:
            return None
        return (f"{sig} {badge}\n💡 {explain_signal(sig)}\n\n"
                f"종목: {name} ({code})\n"
                f"현재가: {format_price(market, info['close'])}\n"
                f"목표가: {format_price(market, info['target'])}"
                f"{build_extras_text(df)}")

    # MACD
    if strategy == "macd":
        f = entry.get("macd_fast", 12)
        s = entry.get("macd_slow", 26)
        sg = entry.get("macd_signal", 9)
        sig, info = check_macd_cross(df, f, s, sg)
        if not sig:
            return None
        return (f"{sig} {badge}\n💡 {explain_signal(sig)}\n\n"
                f"종목: {name} ({code})\n"
                f"봉단위: {unit_label}\n"
                f"MACD({f},{s},{sg})\n"
                f"종가: {format_price(market, info['close'])}\n"
                f"MACD: {info['macd']:.2f}\n"
                f"시그널: {info['signal']:.2f}\n"
                f"히스토그램: {info['hist']:.2f}"
                f"{build_extras_text(df)}")

    # BB
    if strategy == "bb":
        p = entry.get("bb_period", 20)
        std = entry.get("bb_std", 2.0)
        sig, info = check_bollinger(df, p, std)
        if not sig:
            return None
        return (f"{sig} {badge}\n💡 {explain_signal(sig)}\n\n"
                f"종목: {name} ({code})\n"
                f"봉단위: {unit_label}\n"
                f"BB({p}, {std})\n"
                f"종가: {format_price(market, info['close'])}\n"
                f"상단: {format_price(market, info['upper'])}\n"
                f"하단: {format_price(market, info['lower'])}"
                f"{build_extras_text(df)}")

    # 이평선 / 크로스
    short_p = entry.get("ma_period")
    long_p = entry.get("ma_long_period")
    if short_p is None:
        return None
    if long_p is None:
        return ma_event(entry, df)
    # 크로스
    sig, info = check_cross(df, short_p, long_p)
    if not sig:
        return None
    return (f"{sig} {badge}\n💡 {explain_signal(sig)}\n\n"
            f"종목: {name} ({code})\n"
            f"봉단위: {unit_label}\n"
            f"{short_p}×{long_p} 크로스\n"
            f"종가: {format_price(market, info['close'])}\n"
            f"단기({short_p}): {format_price(market, info['short_ma'])}\n"
            f"장기({long_p}): {format_price(market, info['long_ma'])}"
            f"{build_extras_text(df)}")


# ==================== 메인 ====================

def load_watchlist():
    """watchlist.json 읽기. 마켓별로 필터링은 main에서."""
    p = Path("watchlist.json")
    if not p.exists():
        log("⚠️ watchlist.json 파일 없음")
        return []
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        log(f"watchlist.json 파싱 에러: {e}")
        return []


def main():
    """검사할 마켓 인자 받기. 'kr' 'us' 'crypto' 중 하나."""
    if len(sys.argv) < 2:
        log("사용법: python alert_bot_daily.py [kr|us|crypto]")
        sys.exit(1)
    target_market = sys.argv[1].lower()
    if target_market not in (MARKET_KR, MARKET_US, MARKET_CRYPTO):
        log(f"잘못된 마켓: {target_market}")
        sys.exit(1)

    log(f"=== 일봉 검사 시작 · 마켓: {target_market} ===")

    watchlist = load_watchlist()
    if not watchlist:
        log("워치리스트 비어있음")
        return

    # 마켓별 필터 + 일/주/월봉만
    entries = [e for e in watchlist
                  if e.get("market") == target_market
                  and e.get("enabled", True) and e.get("ma_unit") in (UNIT_DAY, UNIT_WEEK, UNIT_MONTH, "price")]
    log(f"검사 대상: {len(entries)}개 신호")
    if not entries:
        return

    token = None
    if target_market == MARKET_KR:
        import exchange_calendars as xc
        calendar = xc.get_calendar("XKRX")
        now = datetime.now(timezone(timedelta(hours=9)))
        session = pd.Timestamp(now.date())
        if not calendar.is_session(session) or now < calendar.session_close(session):
            log("국내 휴장일 또는 정규장 마감 전 · 검사 생략")
            return 0
        try:
            token = get_kis_token()
            if not token:
                raise RuntimeError("KIS secrets missing")
        except Exception as exc:
            log(f"KIS 토큰 발급 실패 ({type(exc).__name__})")
            log("국내 일봉은 대체 시세를 확인합니다.")

    groups = {}
    for e in entries:
        unit = UNIT_DAY if e["ma_unit"] == "price" else e["ma_unit"]
        groups.setdefault((e["code"], unit), []).append(e)
    failures = sent = 0
    for (code, unit), rules in groups.items():
        try:
            if target_market == MARKET_KR:
                time.sleep(0.6)
            if target_market == MARKET_KR and unit == UNIT_DAY:
                frame = domestic_daily(code, token, required_bars(rules))
            else:
                frame = fetch_data(target_market, code, unit, token, required_bars(rules))
            if frame.empty:
                raise ValueError("empty history")
            log(f"{code} {unit} · {len(frame)}개 봉 · 마지막 {frame.index[-1]:%Y-%m-%d}")
            messages, insufficient = collect_messages(rules, frame)
            failures += insufficient
            for message in messages:
                if frame.attrs.get("source"):
                    message += f"\n시세 출처 · {frame.attrs['source']}"
                if send_telegram(message):
                    sent += 1
                else:
                    failures += 1
                time.sleep(0.5)
        except Exception as exc:
            log(f"{code} {unit} 검사 실패 ({type(exc).__name__})")
            failures += 1
    log(f"검사 완료 · 발송 성공 {sent}개 · 오류 또는 이력 부족 {failures}개")
    return int(failures > 0)


def required_bars(rules):
    # Keep enough bars to show trend, even on short moving averages.
    return max(120, *(minimum_bars(e) for e in rules))


def collect_messages(rules, frame):
    """All rules here refer to one asset and one candle series."""
    first = rules[0]
    market, code = first["market"], first["code"]
    unit = UNIT_DAY if first["ma_unit"] == "price" else first["ma_unit"]
    events, messages = [], []
    insufficient = 0
    for e in rules:
        need = minimum_bars(e)
        if len(frame) < need:
            log(f"{code} {unit} 이력 부족 {len(frame)}/{need}")
            insufficient += 1
            continue
        msg = check_entry(e, frame, market, code, e.get("name") or code)
        if not msg:
            continue
        if e["ma_unit"] != "price" and not e.get("ma_long_period") and e.get("strategy") in (None, "ma"):
            events.append((e, msg, trend(frame["close"])))
        elif msg not in messages:
            messages.append(msg)
    if events:
        name = first.get("name") or code
        symbol = name if name == code else f"{name} ({code})"
        price = format_price(market, frame["close"].iloc[-1])
        title = (f"{MARKET_BADGES[market]} {symbol} · {UNIT_LABELS[unit]} "
                 f"{frame.index[-1]:%Y-%m-%d}\n종가 {price}\n")
        messages.extend(ma_messages(events, title, build_extras_text(frame, include_volume=False)))
    return messages, insufficient


if __name__ == "__main__":
    sys.exit(main())
