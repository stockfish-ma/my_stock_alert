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
from alert_rules import ma_event, trend, telegram_payload, money, context_summary, ma_context, MAEvent, signal_scores, prior_range, alignment_parts, averages, order_text, score_parts

from alert_rules import (trend_panel, trend_raw, trend_ranks, trend_label, heat_line,
                         volume_ratio, calc_rsi, TREND_HISTORY)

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
                self.assertEqual(get.call_count,4)
                self.assertEqual(len(prices),400)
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
        self.assertEqual(daily.required_bars([e]),377)
        self.assertEqual(daily.minimum_bars(e),122)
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
        self.assertIn("이력 부족",lines.pop(1))
        self.assertIn("RSI(14)",lines.pop(1))
        self.assertEqual(lines[:3],["🟢 비트코인 · 20일선 상향 돌파","종가  101원","20일선  100원"])
        self.assertIn("1.00% 위",lines[3])
        self.assertIn("거래량 1.00배",lines[4])
        self.assertIn("봉 내 위치",lines[5])
        self.assertTrue(lines[6].startswith("📌 "))
        self.assertIn("KRW-BTC · 일봉 · 2026-12-29",lines[-1])
        self.assertIn(len(lines),(8,9))
        html = telegram_payload("demo",messages[0])["text"]
        self.assertTrue(html.startswith("<b>"+lines[0]+"</b>"))
        self.assertIn("<blockquote>",html)
        self.assertIn("<b>📊 추세 강도·변화 · 이력 부족</b>",html)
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
        self.assertEqual(msgs[0].count("📊 추세 강도"),1)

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
            self.assertIn("📊 추세 강도",msgs[0].splitlines()[1])
            self.assertIn("RSI(14)",msgs[0])
            self.assertIn("💡",msgs[0])
            self.assertIn("📌",msgs[0])
        msg = intra.format_message(dict(BASE,ma_unit="hour"),"macd",(12,26,9),
                                   dict(signal="🟡 MACD 골든크로스",end=NOW.timestamp(),close=105,detail="MACD",score_gap=0.02),prices)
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
        self.assertIn("과열", heat_line(70))
        self.assertIn("침체", heat_line(30))
        self.assertNotIn("배열",context_summary(["down"],None))
        self.assertNotIn("배열",context_summary(["up"],"이력 부족"))
        self.assertNotIn("거래량",context_summary(["up"],"역배열",float("nan")))
        self.assertIsNone(calc_rsi(frame([100]*22)))

    def test_grouped_summary_has_no_conflicting_claims(self):
        up=MAEvent(20,"상향 돌파",98,100,0.69,False)
        down=MAEvent(60,"하향 이탈",103,100,1.55,True)
        score, text = ma_context([up,down],"정배열",None,self.regular_bars())
        self.assertIn("이력 부족",score)
        self.assertIn("달라요",text)
        self.assertNotIn("거래량",text)
        self.assertIn("닿아",ma_context([MAEvent(20,"상향 돌파",100,100,None,False)],"역배열",None,self.regular_bars())[1])
        for kind in ("near","touch","band","up","down"):
            for alignment in ("정배열","역배열","혼조",None):
                part = context_summary([kind],alignment,0.69)
                self.assertTrue(1 <= len(part.splitlines()) <= 2)
                self.assertNotIn("매수하세요",part)

    @staticmethod
    def regular_bars():
        df = frame([100.0]*130)
        df["high"],df["low"]=101.0,99.0
        return df

    def test_all_six_arrangements_at_wide_spacing(self):
        budgets = {
            (20,60,120):(30,0), (20,120,60):(22,8), (60,20,120):(18,12),
            (60,120,20):(8,22), (120,20,60):(12,18), (120,60,20):(0,30)
        }
        for order, expected in budgets.items():
            values=dict(zip(order,(300.0,200.0,100.0)))
            self.assertEqual(signal_scores(alignment_parts(values,1)), (*expected,False))
            x,y,z = (values[i] for i in (20,60,120))
            close=pd.Series([(120*z-60*y)/60]*60+[(60*y-20*x)/40]*40+[x]*20)
            self.assertEqual(order_text(close),">".join(map(str,order)))
            self.assertEqual(signal_scores(alignment_parts(averages(close),1)),(*expected,False))

    def test_rank_ties_and_tiny_crossings(self):
        self.assertEqual(order_text(pd.Series([99]*120)),"20=60=120")
        for difference in (0,0.0001,-0.0001):
            p=alignment_parts({20:100+difference,60:100,120:100},1)
            self.assertLess(sum(abs(v) for v in p.values()),0.002)
        p=alignment_parts({20:104,60:102,120:100},2)
        self.assertAlmostEqual(p["ma20_60"]/p["ma60_120"],1.5)
        self.assertTrue(0 < sum(p.values()) < 30)

    def test_smooth_distance_volume_and_rsi(self):
        df=self.regular_bars()
        self.assertEqual(prior_range(df),2)
        tiny=score_parts(df,0.1,1.49,54.99)
        large=score_parts(df,3,1.49,54.99)
        self.assertLess(tiny["breakout"],large["breakout"])
        for ratio in (1.0,1.5):
            low=score_parts(df,3,ratio-.01,54.99)
            high=score_parts(df,3,ratio,55)
            self.assertTrue(0<high["volume"]-low["volume"]<0.1)
            self.assertTrue(0<high["rsi"]-low["rsi"]<0.01)
        self.assertEqual(signal_scores(score_parts(df,0,10,50)),(0,0,False))
        self.assertEqual(signal_scores(score_parts(df,2,1,60))[0],
                         signal_scores(score_parts(df,-2,1,40))[1])
        self.assertLess(score_parts(df*2,1,1,50)["breakout"],score_parts(df,1,1,50)["breakout"])
        self.assertEqual(signal_scores(score_parts(df*10,10,1,50)),signal_scores(score_parts(df,1,1,50)))

    def test_neutral_mixed_or_missing_inputs(self):
        df=self.regular_bars()
        for gap in (0, 0.1, -1.2, 2, 500):
            for ratio in (0.0,0.99,1.5,5.0):
                for rsi in (0,49.9,75,100):
                    values=score_parts(df,gap,ratio,rsi)
                    buy,sell,partial=signal_scores(values)
                    self.assertFalse(partial)
                    self.assertTrue(0<=buy<=100 and 0<=sell<=100)
                    self.assertLessEqual(buy+sell,100.1)
        self.assertTrue(signal_scores(score_parts(df.iloc[-15:],1,None,None))[2])
        self.assertTrue(signal_scores(score_parts(df,1,1.8,50,show_trend=False))[2])
        self.assertIsNone(prior_range(frame([100]*120)))
        self.assertEqual(signal_scores(score_parts(frame([100]*120),1,1,50)),(0,0,True))
        missing=score_parts(df.iloc[-70:],0,1.5,50)
        self.assertIsNone(missing["ma60_120"])
        self.assertEqual(missing["ma20_60"],0)

    def test_score_mixed_and_confirmed(self):
        df=self.regular_bars()
        up=MAEvent(20,"상향 돌파",98,100,1.5,False)
        down=MAEvent(60,"하향 이탈",101,100,1.5,False)
        self.assertEqual(ma_context([up,down],"혼조",50,df)[0],trend_panel(df,"day",50))
        self.assertEqual(ma_context([up,up],"혼조",50,df),ma_context([up],"혼조",50,df))
        df.iloc[-1,df.columns.get_loc("close")]=100.75
        self.assertEqual(prior_range(df),2)
        self.assertAlmostEqual(score_parts(df,1,1,50)["position"],7.5)
        self.assertGreater(score_parts(df,1,1,50)["slope"],0)

    def test_score_same_daily_and_intraday(self):
        df=self.sample_history()
        want=daily.collect_messages([BASE],df)[0][0].splitlines()[1]
        self.assertIn("/100",want)
        e=dict(BASE,ma_unit="5m")
        rows=[[int(NOW.timestamp())-300*(len(df)-i),*r] for i,r in enumerate(df[["open","high","low","close","volume"]].values)]
        state=intra.empty_state()
        send=Mock(return_value=True)
        intra.evaluate_ma_group([e],rows[:-1],state,NOW,send)
        self.assertEqual(intra.evaluate_ma_group([e],rows,state,NOW,send),1)
        self.assertEqual(send.call_args.args[0].splitlines()[1],want)

        self.assertIn("직전 봉",send.call_args.args[0])
        self.assertIn("5봉 전",send.call_args.args[0])

    @staticmethod
    def sample_history():
        from math import sin
        prices=[100+2*sin(i/9)+sin(i/5) for i in range(402)]+[94,106]
        df=frame(prices)
        df["high"]+=1.2
        df["low"]-=0.9
        return df

    def test_rank_reference_excludes_current_and_future(self):
        self.assertEqual(trend_ranks([0]*60+[0])[-1],50)
        self.assertEqual(trend_ranks([0]*60+[1])[-1],100)
        self.assertEqual(trend_ranks([0]*60+[-1])[-1],0)
        self.assertEqual(trend_ranks([0]*59+[None,1])[-1],None)
        self.assertEqual(trend_ranks([9]*40+[0]*252+[1])[-1],100)
        f=self.sample_history()
        now=trend_ranks(trend_raw(f))
        for i in range(1,6):
            before=trend_ranks(trend_raw(f.iloc[:-i]))
            self.assertEqual(before[-1],now[-1-i])

    def test_rolling_same_as_scalar(self):
        f=self.sample_history().tail(TREND_HISTORY)
        raw=trend_raw(f)
        self.assertEqual(len(raw),258)
        for i in range(119,len(f),9):
            b=f.iloc[:i+1]
            gap=b.close.iloc[-1]-b.close.iloc[-20:].mean()
            parts=score_parts(b,gap,volume_ratio(b.volume,i),calc_rsi(b))
            pos,neg,missing=signal_scores(parts)
            self.assertFalse(missing)
            self.assertAlmostEqual(raw[i-119],pos-neg)

    def test_strength_and_heat_boundaries(self):
        labels=["매우 강한 하락","강한 하락","하락","방향 불분명","상승","강한 상승","매우 강한 상승"]
        self.assertEqual([trend_label(x) for x in [0,10,25,40,60,75,90]],labels)
        for r,word in [(0,"침체"),(30,"침체"),(30.01,"중립"),(69.99,"중립"),
                       (70,"과열"),(100,"과열"),(None,"판정 불가"),(float("nan"),"판정 불가")]:
            self.assertIn(word,heat_line(r))

    def test_no_fake_change_when_history_is_short(self):
        f=self.sample_history()
        self.assertIn("이력 부족",trend_panel(f.tail(179)))
        self.assertIn("5일 전 자료 부족",trend_panel(f.tail(184)))
        self.assertIn("흐름",trend_panel(f.tail(185)))
        self.assertIn("유효 데이터 부족",trend_panel(frame([100]*400)))
        self.assertIn("판정 불가",trend_panel(frame([100]*400)))

    def test_unified_panel_and_changes(self):
        f=self.sample_history()
        rules=[dict(BASE,ma_period=n) for n in (20,60,120)]
        msg=daily.collect_messages(rules,f)[0][0]
        lines=msg.splitlines()
        for token in ("추세 강도","전일","5일 전","흐름","RSI(14)"):
            self.assertEqual(msg.count(token),1)
        self.assertNotIn("매수",msg)
        self.assertNotIn("매도",msg)
        self.assertIn("<b>"+lines[1]+"</b>",telegram_payload("demo",msg)["text"])
        self.assertEqual(lines[3].count("→"),5)
        self.assertIn("5주 전",trend_panel(f,"week"))
        self.assertIn("5개월 전",trend_panel(f,"month"))
        for rule in rules+[dict(BASE,ma_unit="price",price_target=100)]:
            other=daily.collect_messages([rule],f)[0][0]
            self.assertEqual(other.splitlines()[1:5],lines[1:5])

    def test_signed_changes(self):
        with patch("alert_rules.trend_ranks",return_value=[70,60,55,40,25.1,45.6]):
            text=trend_panel(self.sample_history(),"day",52.1)
        self.assertIn("전일 +20.5점 · 5일 전 -24.4점",text)
        self.assertIn("중립 · RSI(14) 52.1",text)


    @patch.object(daily.time, "sleep")
    def test_upbit_optional_older_page_failure_keeps_signal(self, sleep):
        candles = [candle(NOW.replace(minute=0)-timedelta(days=i+1), p)
                   for i,p in enumerate([105,95]+[100]*198)]
        with patch.object(daily.requests, "get", side_effect=[Mock(json=lambda:candles),ValueError()]), \
             patch.object(daily.requests, "RequestException", RuntimeError):
            f=daily.upbit_fetch("KRW-BTC",min_bars=TREND_HISTORY,now=NOW)
        self.assertEqual(len(f),200)
        self.assertEqual(ma_event(BASE,f).signal,"상향 돌파")

if __name__ == "__main__":
    unittest.main()
