import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

p = Path(__file__).resolve().parents[1] / "alert_bot_intraday.py"
spec = importlib.util.spec_from_file_location("intraday", p)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
UTC = timezone.utc


def t(hour, minute):
    return datetime(2026, 12, 29, hour, minute, tzinfo=UTC)


def row(time, price):
    return [m.epoch(time), price, price, price, price, 10]


class IntradayTest(unittest.TestCase):
    def test_expected_close_with_grace_and_partial(self):
        session = (t(0, 0), t(6, 30))
        self.assertEqual(m.expected_close(t(1, 1), "hour", session), None)
        self.assertEqual(m.expected_close(t(1, 2), "hour", session), m.epoch(t(1, 0)))
        self.assertEqual(m.expected_close(t(6, 32), "hour", session), m.epoch(t(6, 30)))
        self.assertEqual(m.expected_close(t(6, 31), "hour", session), m.epoch(t(6, 0)))

    def test_minute_aggregation_and_final_auction(self):
        session = (t(0, 0), t(6, 30))
        minutes = [row(t(0, 0) + timedelta(minutes=i), 100 + i) for i in range(391)]
        bars = m.aggregate_kr(minutes, "hour", session, t(6, 32))
        self.assertEqual(len(bars), 7)
        self.assertEqual(bars[-1][0], m.epoch(t(6, 30)))
        self.assertEqual(bars[-1][4], 490)
        self.assertEqual(len(m.aggregate_kr(minutes, "hour", session, t(6, 29))), 6)

    def test_incomplete_bar_is_not_accepted(self):
        session = (t(0, 0), t(6, 30))
        partial = [row(t(0, 0) + timedelta(minutes=i), 100) for i in range(3)]
        self.assertEqual(m.aggregate_kr(partial, "5m", session, t(0, 7)), [])

    def test_duplicate_and_failed_send(self):
        e = {"market": "crypto", "code": "KRW-BTC", "ma_unit": "5m", "ma_period": 2}
        prices = [10, 11, 10, 9, 12]
        rows = [row(t(0, 0) + timedelta(minutes=5*i), price) for i, price in enumerate(prices)]
        st = m.empty_state()
        sent = []
        send = lambda msg: (sent.append(msg) or True)
        self.assertEqual(m.evaluate_entry(e, rows[:-1], st, t(0, 22), send), 0)
        self.assertEqual(len(sent), 0)
        with self.assertRaises(RuntimeError):
            m.evaluate_entry(e, rows, st, t(0, 22), lambda msg: False)
        self.assertEqual(m.evaluate_entry(e, rows, st, t(0, 22), send), 1)
        self.assertEqual(m.evaluate_entry(e, rows, st, t(0, 27), send), 0)
        self.assertEqual(len(sent), 1)

    def test_delayed_catchup(self):
        e = {"market": "us", "code": "TEST", "ma_unit": "5m", "ma_period": 2}
        rows = [row(t(0, 0) + timedelta(minutes=5*i), v) for i,v in enumerate([10,11,10,9,12,8,13])]
        st = m.empty_state()
        self.assertEqual(m.evaluate_entry(e, rows[:4], st, t(0, 17), lambda _: True), 0)
        self.assertEqual(m.evaluate_entry(e, rows, st, t(0, 32), lambda _: True), 3)

    def test_initial_cache_loss_no_stale_alerts(self):
        e = {"market": "us", "code": "TEST", "ma_unit": "5m", "ma_period": 2}
        rows = [row(t(0, 0) + timedelta(minutes=5*i), v) for i,v in enumerate([10,11,10,9,12])]
        st = m.empty_state()
        self.assertEqual(m.evaluate_entry(e, rows, st, t(0, 22), lambda _: self.fail("Unexpected send")), 0)

    def test_state_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "state.json"
            state = m.empty_state()
            state["watermarks"]["key"] = 42
            m.save_state(state, f)
            self.assertEqual(m.load_state(f), state)

    def test_strategy_params_and_filter(self):
        w = [
            {"market":"kr", "code":"005930", "ma_unit":"hour", "ma_period":5, "ma_long_period":20},
            {"market":"kr", "code":"005930", "ma_unit":"day", "ma_period":5},
        ]
        self.assertEqual(m.intraday_entries(w), w[:1])
        self.assertEqual(m.entry_params(w[0]), ("cross", (5,20)))
        self.assertEqual(m.entry_params({"strategy":"macd"}), ("macd", (12,26,9)))
        self.assertEqual(m.entry_params({"strategy":"bb"}), ("bb", (20,2)))
        with self.assertRaises(ValueError):
            m.entry_params({"ma_period":501})


    def test_bb_high_touch_without_close_breakout(self):
        rows = [row(t(0, 5*i), v) for i, v in enumerate([9,10,11,10])]
        rows[-1][2] = 15
        self.assertIn("상단", m.signals(rows, "bb", (3, 2)).iloc[-1]["signal"])

    def test_cross_from_equal_ma(self):
        rows = [row(t(0, 5*i), v) for i, v in enumerate([10,10,10,11])]
        self.assertIn("골든", m.signals(rows, "cross", (2,3)).iloc[-1]["signal"])

    def test_no_signals_from_in_progress_bar(self):
        e = {"market": "crypto", "code": "KRW-BTC", "ma_unit": "5m", "ma_period": 2}
        rows = [row(t(0,i*5), v) for i,v in enumerate([10,11,10,9,13])]
        st = m.empty_state()
        m.evaluate_entry(e, rows[:4], st, t(0,17), lambda _: True)
        self.assertEqual(m.evaluate_entry(e, rows, st, t(0,21), lambda _: self.fail()), 0)
        self.assertEqual(m.evaluate_entry(e, rows, st, t(0,22), lambda _: True), 1)

    def test_kr_auction_after_silent_minutes(self):
        session = (t(0,0), t(6,30))
        rows = [row(t(6,19), 98), row(t(6,30), 100)]
        bars = m.aggregate_kr(rows, "5m", session, t(6,32))
        self.assertEqual(bars[-1][4], 100)

    def test_upbit_completed_bars(self):
        api = m.MarketData.__new__(m.MarketData)
        def request(method,url,params):
            self.assertTrue(url.endswith("/15"))
            return [{"candle_date_time_utc": "2026-12-29T00:" + stamp + ":00",
                     "opening_price": 1, "low_price": 1, "high_price": 2, "trade_price": 2}
                    for stamp in ("30", "15", "00")]
        api.request = request
        result = api.crypto("KRW-BTC", "15m", 200, t(0,32))
        self.assertEqual([x[0] for x in result], [m.epoch(t(0,15)),m.epoch(t(0,30))])

    def test_yahoo_end_of_early_session(self):
        import pandas as pd
        from unittest.mock import patch, MagicMock
        calendar = MagicMock()
        calendar.is_session.return_value = True
        calendar.session_open.return_value = pd.Timestamp(t(14,30))
        calendar.session_close.return_value = pd.Timestamp(t(18,0))
        frame = pd.DataFrame([[2,2,1,1,5]]*3,
                index=pd.DatetimeIndex([t(16,30),t(17,30),t(18,0)]),
                columns=["Open","High","Low","Close","Volume"])
        yf = MagicMock()
        yf.Ticker.return_value.history.return_value = frame
        api = m.MarketData.__new__(m.MarketData)
        with patch.dict("sys.modules", {"yfinance": yf}):
            rows = api.us("TEST", "hour", 200, t(18,2), calendar)
        self.assertEqual([r[0] for r in rows], [m.epoch(t(17,30)), m.epoch(t(18,0))])

    def test_no_secret_in_token_cache_and_reuse(self):
        api = m.MarketData.__new__(m.MarketData)
        api.token = None
        api.state = m.empty_state()
        api.kis_base, api.kis_key, api.kis_secret = "local", "demo-key", "demo-secret"
        api.request = lambda *a, **k: {"access_token": "fake-access-token", "expires_in": 86400}
        self.assertEqual(api.get_token(), "fake-access-token")
        self.assertNotIn("fake-access-token", str(api.state))
        api.token = None
        api.request = lambda *a, **k: self.fail("cached token should be reused")
        self.assertEqual(api.get_token(), "fake-access-token")


    def test_daily_only_does_not_contact_providers(self):
        from unittest.mock import patch
        w = [{"market":"kr", "code":"005930", "ma_unit":"day", "ma_period":5}]
        with patch.object(m, "load_watchlist", return_value=w), patch.object(m, "MarketData") as mock:
            self.assertEqual(m.run(), 0)
            mock.assert_not_called()

    def test_live_loop_with_fake_sources_across_runs(self):
        from unittest.mock import patch, MagicMock
        import os
        import sys
        w = [{"market":"crypto", "code":"KRW-BTC", "ma_unit":"5m", "ma_period":2}]
        api = MagicMock()
        prices = [row(t(0, 5*i), p) for i, p in enumerate([10,11,10,9,12])]
        api.crypto.side_effect = [prices[:-1], prices]
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict(sys.modules, {"exchange_calendars": MagicMock()}), \
                patch.dict(os.environ, {"TELEGRAM_TOKEN":"fake", "TELEGRAM_CHAT_ID":"fake"}), \
                patch.object(m, "load_watchlist", return_value=w+w), \
                patch.object(m, "now_utc", side_effect=[t(0,17),t(0,22),t(0,23)]), \
                patch.object(m, "MarketData", return_value=api):
            before = os.getcwd()
            try:
                os.chdir(tmp)
                for _ in range(3):
                    self.assertEqual(m.run(), 0)
                api.send.assert_called_once()
                self.assertIn("상향 돌파", api.send.call_args[0][0])
                self.assertEqual(api.crypto.call_count, 2)
            finally:
                os.chdir(before)


if __name__ == "__main__":
    unittest.main()
