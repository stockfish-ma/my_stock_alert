"""No network or secret required. Reproduce both daily alert regressions."""
from datetime import datetime, timedelta, timezone
import sys
import unittest
from unittest.mock import Mock, patch
import pandas as pd
try:
    import requests
except ModuleNotFoundError:
    sys.modules["requests"] = Mock()
import alert_bot_daily as daily
import alert_bot_intraday as intra
from alert_rules import ma_event, trend, telegram_payload, money, context_summary, ma_context, MAEvent, signal_scores, score_line

UTC = timezone.utc
NOW = datetime(2026,12,30,0,17,tzinfo=UTC)
BASE = dict(code="005930", market="kr", ma_unit="day", ma_period=120)


def frame(prices, volumes=None):
    return pd.DataFrame({"close": prices, "high": prices, "low": prices, "open": prices,
                         "volume": volumes or [10]*len(prices)},
                        index=pd.date_range(end="2026-12-29", periods=len(prices)))


def candle(dt, close):
    return dict(candle_date_time_utc=dt.strftime("%Y-%m-%dT%H:%M:%S"),
                opening_price=100, high_price=120, low_price=90,
                trade_price=close, candle_acc_trade_volume=30)


class Daily(unittest.TestCase):
    @patch.object(daily.time, "sleep")
    def test_kr_second_page_both_directions(self, sleep):
        for code, pivot, signal in [("005930",[95,105],"상향 돌파"), ("000660",[105,95],"하향 이탈")]:
            def api(url, headers, params, timeout):
                self.assertEqual(params["FID_INPUT_ISCD"],code)
                dates = pd.bdate_range(end=params["FID_INPUT_DATE_2"], periods=100)[::-1]
                items = [dict(stck_bsop_date=d.strftime("%Y%m%d"), stck_oprc=100, stck_hgpr=110,
                              stck_lwpr=90, stck_clpr=(pivot[1-i] if i<2 and get.call_count==1 else 100),
                              acml_vol=10) for i,d in enumerate(dates)]
                return Mock(ok=True, json=lambda:dict(rt_cd="0",output2=items[::-1]))
            with patch.object(daily.requests, "get", side_effect=api) as get:
                rules = [dict(BASE, code=code, ma_period=p) for p in (60,120)]
                prices = daily.fetch_data("kr",code,"day","mock",daily.required_bars(rules))
                self.assertEqual(get.call_count,2)
                self.assertEqual(len(prices),200)
                self.assertTrue(prices.index.is_unique and prices.index.is_monotonic_increasing)
                messages, missing = daily.collect_messages(rules, prices)
                self.assertEqual((len(messages), missing), (1,0))
                self.assertIn("120일선", messages[0])
                self.assertIn("60일선", messages[0])
                self.assertIn(signal, messages[0])

    def test_upbit_excludes_unfinished_day_and_retains_120_cross(self):
        candles = [candle(NOW.replace(minute=0)-timedelta(days=i), p)
                   for i,p in enumerate([50,105,95]+[100]*119)]
        with patch.object(daily.requests, "get",return_value=Mock(json=lambda:candles)) as get:
            prices = daily.upbit_fetch("KRW-BTC",now=NOW)
            self.assertEqual(get.call_args.kwargs["params"]["to"],"2026-12-30T00:00:00Z")
            self.assertEqual(prices.index[-1],pd.Timestamp("2026-12-29 09:00"))
            self.assertEqual(len(prices),121)
            self.assertIn("상향 돌파",ma_event(BASE,prices).signal)

    def test_upbit_before_and_at_rollover(self):
        with patch.object(daily.requests, "get",return_value=Mock(json=lambda:[])) as get:
            for instant,day in [(NOW.replace(minute=0)-timedelta(seconds=1),29),(NOW.replace(minute=0),30)]:
                daily.upbit_fetch("KRW-BTC",now=instant)
                self.assertEqual(get.call_args.kwargs["params"]["to"],f"2026-12-{day}T00:00:00Z")

    @patch.object(daily.time, "sleep")
    def test_upbit_long_history(self, sleep):
        def get(url, params, timeout):
            self.assertLessEqual(params["count"],200)
            t = datetime.fromisoformat(params["to"])
            return Mock(json=lambda:[candle(t-timedelta(days=i+1),100) for i in range(params["count"])])
        with patch.object(daily.requests, "get",side_effect=get):
            df = daily.upbit_fetch("KRW-BTC",min_bars=502,now=NOW)
            self.assertGreaterEqual(len(df),502)
            self.assertTrue(df.index.is_unique)

    def test_missing_history_does_not_hide_shorter_condition(self):
        rules = [BASE, dict(BASE,ma_period=60)]
        messages, missing = daily.collect_messages(rules, frame([100]*98+[90,110]))
        self.assertEqual((len(messages), missing),(1,1))
        self.assertIn("60일선",messages[0])
        self.assertNotIn("120일선",messages[0])

    def test_confirmation(self):
        e = dict(BASE,confirm_bar=True)
        self.assertEqual(daily.required_bars([e]),122)
        self.assertIsNone(ma_event(e, frame([100]*120+[90,105])))
        self.assertIsNone(ma_event(e, frame([100]*119+[90,105,95])))
        self.assertIn("다음 봉도",ma_event(e, frame([100]*119+[90,105,106])).explain())
        self.assertIn("하향 이탈",ma_event(e, frame([100]*119+[110,95,94])).signal)

    def test_volume_uses_20_prior_bars_and_breakout_volume(self):
        prices = [100]*119+[90,105,106]
        e = dict(BASE,volume_only=True,confirm_bar=True)
        self.assertIn("🔥",ma_event(e,frame(prices,[10]*120+[15,2])).volume_text())
        self.assertIsNone(ma_event(e,frame(prices,[10]*120+[14,22])))
        self.assertIn("상향 돌파",ma_event(BASE,frame(prices[:-1])).signal)

    def test_near_cross_and_staying_inside(self):
        e = dict(BASE,near_pct=1)
        a = [100]*119+[95,99.5]
        self.assertIn("근접",ma_event(e,frame(a)).signal)
        self.assertIsNone(ma_event(e,frame(a+[99.6])))
        self.assertIn("상향 돌파",ma_event(e,frame(a+[100.2])).signal)
        self.assertIsNone(ma_event(BASE,frame(a)))
        self.assertIn("근접",ma_event(e,frame([100]*119+[104,100.5])).signal)

    def test_trend_and_optout(self):
        self.assertEqual(trend(pd.Series(range(120))),"정배열")
        self.assertEqual(trend(pd.Series(range(120,0,-1))),"역배열")
        self.assertEqual(trend(pd.Series([20]*120)),"혼조")
        self.assertEqual(trend(pd.Series([20]*20)),"이력 부족")
        rules = [BASE,dict(BASE,ma_period=60,merge_ma=False,show_trend=False)]
        messages,_ = daily.collect_messages(rules,frame([100]*119+[90,110]))
        self.assertEqual(len(messages),2)
        self.assertNotIn("배열",messages[-1])

    def test_intraday_group_remains_retryable(self):
        now = NOW.replace(minute=0)
        prices = [100]*120+[90,105]
        rows = [[int((now-timedelta(minutes=5*(len(prices)-i))).timestamp()),v,v,v,v,10]
                for i,v in enumerate(prices)]
        rules = [dict(BASE,ma_period=p,ma_unit="5m") for p in (60,120)]
        state = intra.empty_state()
        send = Mock(return_value=False)
        intra.evaluate_ma_group(rules,rows[:-1],state,now,send)
        with self.assertRaises(RuntimeError):
            intra.evaluate_ma_group(rules,rows,state,now,send)
        send = Mock(return_value=True)
        self.assertEqual(intra.evaluate_ma_group(rules,rows,state,now,send),1)
        self.assertEqual(intra.evaluate_ma_group(rules,rows,state,now,send),0)
        send.assert_called_once()
        self.assertIn("120봉선",send.call_args.args[0])
        self.assertIn("60봉선",send.call_args.args[0])
        self.assertEqual(send.call_args.args[0].count("📌"),1)

    def test_explanations(self):
        up = ma_event(BASE,frame([100]*119+[90,105]))
        down = ma_event(BASE,frame([100]*119+[105,90]))
        self.assertEqual(up.distance(),"5.04% 위")
        self.assertIn("5.04% 위",up.explain())
        self.assertEqual(down.distance(),"9.96% 아래")
        self.assertIn("9.96% 아래",down.explain())
        self.assertIn("선에 닿았어요",ma_event(dict(BASE,ma_period=2),frame([105,90,90])).explain())
        self.assertIn("120봉선",ma_event(dict(BASE,ma_unit="5m"),frame([100]*119+[90,105])).label("5m"))
        self.assertIn("시그널선 아래",daily.explain_signal("MACD 데드크로스"))
        self.assertIn("단기 이평선",daily.explain_signal("골든크로스"))
        self.assertIn("저가",daily.explain_signal("BB 하단 터치"))
        self.assertIn("목표가 이상",daily.explain_signal("상향 도달"))

    def test_kr_fallback_complete_and_fresh(self):
        good = frame([100]*119+[90,110])
        today = good.index[-1].date()
        with patch.object(daily,"kis_fetch_period",side_effect=TimeoutError), \
             patch.object(daily,"yf_fetch",return_value=good) as yf:
            df = daily.domestic_daily("005930","mock",121,today=today)
            self.assertIn("Yahoo",df.attrs["source"])
            self.assertIn("상향 돌파",ma_event(BASE,df).signal)
            self.assertEqual(yf.call_args.args[0],"005930.KS")
            self.assertTrue(daily.domestic_daily("005930",None,121,today=today+timedelta(days=1)).empty)

    def test_kr_prefers_complete_kis(self):
        df = frame([100]*121)
        with patch.object(daily,"kis_fetch_period",return_value=df), patch.object(daily,"yf_fetch") as yf:
            self.assertIs(daily.domestic_daily("000660","mock",121,today=df.index[-1].date()),df)
            yf.assert_not_called()

    def test_telegram_compact_summary(self):
        e = dict(code="KRW-BTC", market="crypto", ma_unit="day", ma_period=20)
        messages,errors = daily.collect_messages([e],frame([100]*120+[99,101]))
        self.assertFalse(errors)
        lines = messages[0].splitlines()
        self.assertEqual(lines.pop(1),"🟢 매수 60점  │  🔴 매도 0점")
        self.assertEqual(lines[:3],["🟢 비트코인 · 20일선 상향 돌파","종가  101원","20일선  100원"])
        self.assertIn("1.00% 위",lines[3])
        self.assertIn("거래량 1.00배",lines[4])
        self.assertIn("RSI",lines[5])
        self.assertTrue(lines[6].startswith("📌 "))
        self.assertIn("KRW-BTC · 일봉 · 2026-12-29",lines[-1])
        self.assertIn(len(lines),(8,9))
        html = telegram_payload("demo",messages[0])["text"]
        self.assertTrue(html.startswith("<b>"+lines[0]+"</b>"))
        self.assertIn("<blockquote>",html)
        self.assertIn("<b>🟢 매수 60점  │  🔴 매도 0점</b>",html)
        self.assertIn("종가  <b>101원</b>",html)

    def test_merged_lines_not_repeated(self):
        rules = [dict(BASE, ma_period=n) for n in (20,60,120)]
        msgs, missing = daily.collect_messages(rules,frame([100]*120+[95,105]))
        self.assertEqual((len(msgs), missing), (1,0))
        self.assertIn("이평선 3개 상향 돌파",msgs[0])
        for part in ("\n20일선","\n60일선","\n120일선","종가  ","거래량","RSI","💡"):
            self.assertEqual(msgs[0].count(part),1)
        self.assertEqual(msgs[0].count("5.00% 위"),3)
        self.assertEqual(msgs[0].count("📌"),1)
        self.assertEqual(msgs[0].count("🟢 매수 "),1)

    def test_telegram_html_preserves_watchlist_text(self):
        e = dict(BASE,name="A&B <i>name</i>\\nline")
        msgs,_ = daily.collect_messages([e],frame([100]*119+[99,101]))
        payload=telegram_payload("demo",msgs[0])
        self.assertIn("A&amp;B &lt;i&gt;name&lt;/i&gt;",payload["text"])
        self.assertEqual(payload["parse_mode"],"HTML")
        self.assertEqual(money(dict(BASE,market="us"),156.7),"$156.70")
        self.assertEqual(money(dict(BASE,market="crypto",code="BTC-ETH"),0.0541),"0.0541 BTC")

    def test_other_signals(self):
        prices=frame([100]*120+[95,110])
        for opts,signal in [
            (dict(ma_unit="price",price_target=100),"상향 도달"),
            (dict(ma_period=2,ma_long_period=5),"골든크로스"),
            (dict(strategy="macd"),"MACD 골든크로스"),
            (dict(strategy="bb"),"BB 상단 터치")
        ]:
            msgs,_ = daily.collect_messages([dict(BASE,**opts)],prices)
            self.assertIn(signal,msgs[0].splitlines()[0])
            self.assertIn("🟢 매수 ",msgs[0].splitlines()[1])
            self.assertIn("💡",msgs[0])
            self.assertIn("📌",msgs[0])
        msg = intra.format_message(dict(BASE,ma_unit="hour"),"macd",(12,26,9),
                                   dict(signal="🟡 MACD 골든크로스",end=NOW.timestamp(),close=105,detail="MACD"),prices)
        self.assertIn("시간봉 MACD 골든크로스",msg)
        self.assertIn("KST",msg)

    @patch.object(daily.time,"sleep")
    def test_senders_share_safe_markup(self,sleep):
        with patch.object(daily,"TELEGRAM_TOKEN","dummy"),patch.object(daily,"TELEGRAM_CHAT_ID","42"), \
             patch.object(daily.requests,"post",return_value=Mock(ok=True)) as post, \
             patch.dict("os.environ",{"TELEGRAM_TOKEN":"dummy","TELEGRAM_CHAT_ID":"42"}):
            bot=intra.MarketData.__new__(intra.MarketData)
            bot.request=Mock(return_value={"ok":True})
            msg="A & B\n종가  101원\n💡 설명"
            self.assertTrue(daily.send_telegram(msg))
            self.assertTrue(bot.send(msg))
            self.assertEqual(post.call_args.kwargs["data"],bot.request.call_args.kwargs["json"])
            self.assertIn("&amp;",post.call_args.kwargs["data"]["text"])

    def test_btc_rebound_in_bearish_alignment(self):
        rules = [dict(BASE, code="KRW-BTC",market="crypto",ma_period=20)]
        prices = [150]*60+[120]*40+[100]*20+[90,105]
        df = frame(prices, [100]*121+[69])
        messages, errors = daily.collect_messages(rules,df)
        self.assertFalse(errors)
        self.assertEqual(len(messages),1)
        text = messages[0]
        self.assertIn("📌 역배열 속 반등 · 평균 대비 거래량 −31%\n상승 전환은 아직 불분명해요.",text)
        self.assertIn("<b>📌 역배열 속 반등",telegram_payload("demo",text)["text"])
        self.assertEqual(text.count("📌"),1)

    def test_summary_trend_and_volume(self):
        self.assertIn("정배열 속 조정", context_summary(["down"],"정배열",1.511))
        self.assertIn("+51%", context_summary(["down"],"정배열",1.511))
        self.assertIn("혼조", context_summary(["up"],"혼조",1))
        self.assertIn("과매수", context_summary(["up"],"정배열",1.5,70))
        self.assertIn("과매도", context_summary(["down"],"역배열",0.8,30))
        self.assertNotIn("배열",context_summary(["down"],None))
        self.assertNotIn("배열",context_summary(["up"],"이력 부족"))
        self.assertNotIn("거래량",context_summary(["up"],"역배열",float("nan")))
        self.assertIsNone(daily.calc_rsi(frame([100]*22)))

    def test_grouped_summary_has_no_conflicting_claims(self):
        up=MAEvent(20,"상향 돌파",98,100,0.69,False)
        down=MAEvent(60,"하향 이탈",103,100,1.55,True)
        score, text = ma_context([up,down],"정배열",None)
        self.assertIn("일부",score)
        self.assertIn("달라요",text)
        self.assertNotIn("거래량",text)
        self.assertIn("닿아",ma_context([MAEvent(20,"상향 돌파",100,100,None,False)],"역배열",None)[1])
        for kind in ("near","touch","band","up","down"):
            for alignment in ("정배열","역배열","혼조",None):
                part = context_summary([kind],alignment,0.69,52.1)
                self.assertTrue(1 <= len(part.splitlines()) <= 2)
                self.assertNotIn("매수하세요",part)

    def test_score_weights_and_neutral_points(self):
        self.assertEqual(signal_scores(["up"],"역배열",0.69,52.1),(40,30,False))
        self.assertEqual(signal_scores(["down"],"정배열",0.69,47.9),(30,40,False))
        self.assertEqual(signal_scores(["up"],"정배열",1.5,55),(100,0,False))
        self.assertEqual(signal_scores(["down"],"역배열",1.5,45),(0,100,False))
        self.assertEqual(signal_scores(["down"],"혼조",1,50),(0,50,False))
        self.assertEqual(signal_scores(["up"]*3,"혼조",1.499,50),(50,0,False))
        self.assertEqual(signal_scores(["up"],"혼조",0.999,50),(40,0,False))

    def test_neutral_mixed_or_missing_inputs(self):
        for kinds in (["near"],["band"],["touch"],["up","down"],["up","near"]):
            self.assertEqual(signal_scores(kinds,"혼조",3.0,50),(0,0,False))
        self.assertEqual(signal_scores(["up"],"이력 부족",None,None),(40,0,True))
        self.assertEqual(signal_scores(["down"],None,float("nan"),float("nan")),(0,40,True))
        self.assertEqual(signal_scores(["near"],"정배열",3.0,50),(30,0,False))
        self.assertIn("일부",score_line(["up"],None,1.8,50))

    def test_score_same_daily_and_intraday(self):
        df=frame([100]*120+[95,105], [10]*121+[15])
        want=daily.collect_messages([BASE],df)[0][0].splitlines()[1]
        self.assertEqual(want,"🟢 매수 70점  │  🔴 매도 0점")
        e=dict(BASE,ma_unit="5m")
        rows=[[int(NOW.timestamp())-300*(len(df)-i),*r] for i,r in enumerate(df[["open","high","low","close","volume"]].values)]
        state=intra.empty_state()
        send=Mock(return_value=True)
        intra.evaluate_ma_group([e],rows[:-1],state,NOW,send)
        self.assertEqual(intra.evaluate_ma_group([e],rows,state,NOW,send),1)
        self.assertEqual(send.call_args.args[0].splitlines()[1],want)

if __name__ == "__main__":
    unittest.main()
