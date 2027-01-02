import json
import sys
import unittest
from datetime import datetime, timezone, date
from unittest.mock import Mock, patch

import pandas as pd
import alert_bot_intraday as bot
import trend_engine as engine
import trend_feed as feed
from publish_trends import snapshot

ENTRY=dict(market="crypto",code="KRW-BTC",profile="crypto",strategy="trend",ma_unit="trend")
NOW=datetime(2026,12,29,10,2,tzinfo=timezone.utc)
T=int(NOW.timestamp())


def bar(s=50,t=T,below=(),change=0,change3=0):
    return dict(score=s,t=t,below=list(below),periods=[20,60,120],
                change=change,change3=change3,spike=False)


def rows(q=0,t=T):
    return [[t-(129-i)*300,x,x,x,x,100] for i in range(130) if (x:=200+q*i)]


class Rules(unittest.TestCase):
    def test_strength(self):
        self.assertGreater(engine.measure(rows(1))["score"],90)
        self.assertLess(engine.measure(rows(-1))["score"],10)
        self.assertEqual(engine.measure(rows())["score"],50)
        self.assertIsNone(engine.measure(rows()[:23]))
        self.assertEqual(engine.measure(rows()[:80])["periods"],[20,60])
        self.assertAlmostEqual(engine.gap_strength(-.02),-.75)
        self.assertEqual([engine.band(x) for x in [0,21,50,60,100]],list(range(5)))

    def test_profiles_and_normalization(self):
        for p,w in engine.PRESETS.items():
            self.assertEqual(sum(w),100)
            a={u:bar(100 if u=="month" else 0) for u in engine.UNITS}
            self.assertEqual(engine.combine(a,w)[0],w[-1])
            self.assertEqual(engine.combine({"day":bar(75)},w),(75,[None,75,None]))
        with self.assertRaises(ValueError):
            engine.config(dict(ENTRY,weights=[10]*7))
        with self.assertRaises(ValueError):
            engine.config(dict(ENTRY,alerts={"watch":"broken"}))

    def test_120_protection_retry_settings_and_dedup(self):
        e=dict(ENTRY,alerts={"warning":"silent"})
        send=Mock(return_value=True)
        a,_=engine.advance(e,{"day":bar(65)}, {}, T,send)
        b={"day":bar(61,T+86400,[120])}
        with self.assertRaises(RuntimeError):
            engine.advance(e,b,a,T+86400,lambda *a,**k:False)
        c,n=engine.advance(e,b,a,T+86400,send)
        self.assertEqual(n,1)
        text=send.call_args.args[0]
        self.assertTrue(send.call_args.kwargs["silent"])
        for s in ["120일선","61점","▼4","비트코인"]:
            self.assertIn(s,text)
        self.assertNotIn("알림 점수",text)
        self.assertEqual(engine.advance(e,b,c,T+86700,send)[1],0)
        self.assertEqual(engine.advance(dict(e,alerts={"warning":"off"}),b,a,T+86400,send)[1],0)
        self.assertEqual(send.call_count,1)

    def test_crash_escalation_even_if_short_weight_zero(self):
        e=dict(ENTRY,weights=[0,0,0,0,100,0,0])
        send=Mock(return_value=True)
        a,_=engine.advance(e,{"day":bar(95)}, {}, T,send)
        a["last"]={"rank":1,"score":96,"ts":T}
        b={"day":bar(95),"5m":bar(10,T+300,change3=-4)}
        c,n=engine.advance(e,b,a,T+300,send)
        self.assertEqual(n,1)
        self.assertIn("급락",send.call_args.args[0])
        self.assertFalse(send.call_args.kwargs["silent"])
        self.assertEqual(engine.advance(e,b,c,T+600,send)[1],0)
        # First observation must emit a fresh shock, but not replay stale ones.
        self.assertEqual(engine.advance(e,b,{},T+600,send)[1],1)
        self.assertEqual(engine.advance(e,b,{},T+7200,send)[1],0)

    def test_recovery_and_profile_reset(self):
        send=Mock(return_value=True)
        a,_=engine.advance(ENTRY,{"day":bar(23)}, {}, T,send)
        data={"day":bar(56,T+600)}
        self.assertEqual(engine.advance(dict(ENTRY,profile="stock"),data,a,T+600,send)[1],0)
        self.assertEqual(engine.advance(ENTRY,data,a,T+600,send)[1],1)
        self.assertIn("회복",send.call_args.args[0])
        self.assertTrue(send.call_args.kwargs["silent"])

    def test_wire(self):
        api=bot.MarketData(bot.empty_state())
        api.request=Mock(return_value={"ok":True})
        with patch.dict("os.environ",TELEGRAM_TOKEN="demo",TELEGRAM_CHAT_ID="test"),patch.object(bot.time,"sleep"):
            api.send("A < B",silent=True)
            d=api.request.call_args.kwargs["json"]
            self.assertTrue(d["disable_notification"])
            self.assertIn("&lt;",d["text"])
            api.send("normal")
            self.assertNotIn("disable_notification",api.request.call_args.kwargs["json"])

    def test_closed_periods(self):
        import exchange_calendars as xc
        c=feed.closed_periods(datetime(2026,12,1,0,0,20,tzinfo=timezone.utc),"crypto",None)
        self.assertEqual(c["month"][0],date(2026,10,1))
        self.assertEqual(c["day"][0],date(2026,11,29))
        cal=xc.get_calendar("XNYS")
        d=feed.closed_periods(NOW,"us",cal)
        self.assertEqual(d["day"][0],date(2026,12,28))
        self.assertEqual(d["week"][0],date(2026,12,21))
        self.assertEqual(d["month"][0],date(2026,11,1))
        df=pd.DataFrame([r[1:] for r in rows()],columns=["open","high","low","close","volume"],
                        index=pd.date_range(end="2026-12-29",periods=130))
        df.iloc[-1,3]=1
        self.assertEqual(feed.closed_measure(df,"day",*d["day"])["score"],50)

    @patch.object(feed.time,"sleep")
    @patch.object(feed,"slow")
    def test_worker_snapshot_and_cache(self,slow,sleep):
        api=Mock()
        def data(a,m,c,u,target,end,now):
            return bar(55,end)
        slow.side_effect=data
        api.crypto.return_value=rows(0,T-120)
        s=bot.empty_state()
        worker=Mock(wraps=bot)
        worker.save_state=Mock()
        self.assertEqual(feed.scan([ENTRY,ENTRY],api,s,NOW,worker),(0,0))
        self.assertEqual(feed.scan([ENTRY],api,s,NOW,worker),(0,0))
        api.send.assert_not_called()
        self.assertEqual(slow.call_count,3)
        self.assertEqual(api.crypto.call_count,4)
        status=snapshot(json.loads(json.dumps(s)))
        self.assertEqual(status["crypto:KRW-BTC"]["score"],53)
        self.assertNotIn("token",str(status))
        self.assertNotIn("history",str(status))
        self.assertFalse(status["crypto:KRW-BTC"]["partial"])


class Regression(unittest.TestCase):
    stock=dict(ENTRY,market="kr",code="005930",profile="stock")

    def setUp(self):
        self.send=Mock(return_value=True)

    def step(self,state,ts,**parts):
        return engine.advance(self.stock,parts,state,ts,self.send)

    def test_breakout_all_without_prior_weakness(self):
        a,_=self.step({},T,day=bar(45,T,[20,60,120]))
        b,n=self.step(a,T+86400,day=bar(75,T+86400))
        self.assertEqual(n,1)
        self.assertIn("20·60·120일선",self.send.call_args.args[0])
        self.assertIn("상향 돌파",self.send.call_args.args[0])
        self.assertTrue(self.send.call_args.kwargs["silent"])
        self.assertEqual(self.step(b,T+86700,day=bar(75,T+86400))[1],0)
        self.assertEqual(self.send.call_count,1)

    def test_yesterday_does_not_mask_intraday(self):
        a,_=self.step({},T,day=bar(50,T))
        day=bar(35,T+86400,change=-5.5)
        b,n=self.step(a,T+86400,day=day)
        self.assertEqual(n,1)
        c,n=self.step(b,T+86700,day=day,**{"5m":bar(5,T+86700,change3=-7)})
        self.assertEqual(n,1)
        self.assertIn("7.0%",self.send.call_args.args[0])
        self.assertFalse(self.send.call_args.kwargs["silent"])
        d,n=self.step(c,T+87000,day=day,**{"5m":bar(5,T+87000,change3=-7)})
        self.assertEqual(n,0)
        self.assertEqual(self.send.call_count,2)

    def test_new_crash_during_rebaseline(self):
        a,_=self.step({},T,day=bar(50,T))
        a["signature"][1]=[0,0,0,0,100,0,0]
        _,n=self.step(a,T+300,day=bar(50,T),**{"5m":bar(1,T+300,change3=-6)})
        self.assertEqual(n,1)

    def test_more_history_is_not_a_reset(self):
        a,_=self.step({},T,day=bar(50,T),hour=dict(bar(54,T),periods=[20]))
        a["last"]=dict(ts=T,score=50,rank=1)
        b,_=self.step(a,T+3600,day=bar(50,T),hour=dict(bar(54,T+3600),periods=[20,60]))
        self.assertEqual(b["history"][0],a["history"][0])
        self.assertEqual(b["last"],a["last"])
        c,n=self.step(b,T+86400,day=bar(48,T+86400,[120],-6),hour=bar(48,T+86400))
        self.assertEqual(n,1)
        self.assertIn("급락",self.send.call_args.args[0])
        self.assertIn("120일선",self.send.call_args.args[0])

    def test_crash_with_120_and_repeat(self):
        a,_=self.step({},T,day=bar(65,T))
        d=bar(22,T+86400,[120],-7)
        b,n=self.step(a,T+86400,day=d)
        self.assertEqual(n,1)
        self.assertIn("120일선",self.send.call_args.args[0])
        self.assertIn("급락",self.send.call_args.args[0])
        self.assertEqual(self.step(b,T+86500,day=d)[1],0)

    def test_independent_close_next_day_during_short_shock(self):
        a,_=self.step({},T,day=bar(50),**{"5m":bar(50)})
        active=bar(30,T+300,change3=-3)
        b,n=self.step(a,T+300,day=bar(50),**{"5m":active})
        self.assertEqual(n,1)
        c,n=self.step(b,T+600,day=bar(33,T+600,[120],-6),**{"5m":active})
        self.assertEqual(n,1)
        self.assertIn("일봉 6.0%",self.send.call_args.args[0])
        self.assertNotIn("5분봉",self.send.call_args.args[0])
        self.assertIn("120일선",self.send.call_args.args[0])
        self.assertEqual(self.step(c,T+87000,day=bar(25,T+87000,[120],-8))[1],1)

    def test_no_fake_breakout_when_ma_added_or_price_touches_twice(self):
        low=dict(bar(45,T,[20]),periods=[20],above=[])
        touch=dict(bar(48,T+86400),periods=[20,60],above=[60])
        a,_=self.step({},T,day=low)
        b,n=self.step(a,T+86400,day=touch)
        self.assertEqual(n,1)
        self.assertIn("20일선",self.send.call_args.args[0])
        self.assertNotIn("60일선",self.send.call_args.args[0])
        self.assertEqual(self.step(b,T+172800,day=bar(55,T+172800))[1],0)

    def test_breakout_off_and_custom_sound(self):
        a,_=self.step({},T,day=bar(45,T,[60]))
        for mode in ("off","sound"):
            rule=dict(self.stock,alerts={"breakout":mode})
            _,n=engine.advance(rule,{"day":bar(75,T+86400)},a,T+86400,self.send)
            self.assertEqual(n,int(mode=="sound"))
        self.assertFalse(self.send.call_args.kwargs["silent"])

    def test_short_only_before_warmup_retry_and_legacy_migration(self):
        data=rows()[-4:]
        data[-1][4]=182
        p={"5m":engine.quick_change(data,"5m")}
        with self.assertRaises(RuntimeError):
            engine.advance(self.stock,p,{},T,Mock(return_value=False))
        a,n=engine.advance(self.stock,p,{},T,self.send)
        self.assertEqual(n,1)
        self.assertIn("9.0%",self.send.call_args.args[0])
        self.assertIsNone(a["score"])
        self.assertEqual(engine.advance(self.stock,p,a,T+300,self.send)[1],0)
        legacy={"parts":{"day":bar(30,T,change=-6)},"crash":True,"ts":T}
        _,n=self.step(legacy,T+300,day=legacy["parts"]["day"],**{"5m":bar(30,T+300,change3=-7)})
        self.assertEqual(n,1)
        self.assertNotIn("일봉 6.0%",self.send.call_args.args[0])

    def test_daily_only_changes_and_fixed_prior_atr(self):
        import math
        data=rows()
        for r in data:
            r[2],r[3]=202,198
        data[-1][4]=210
        data[-1][2]=216
        # mean differences for a single +10 change, prior TR exactly 4
        a,b,z=10/20,10/60,10/120
        expected=50+.5*(15*math.tanh((a-b)/8)+10*math.tanh((a-z)/8)
                      +15*math.tanh((b-z)/8)+25*math.tanh(b/4)
                      +20*math.tanh((10-b)/8)+15*math.tanh(a/4))
        self.assertEqual(engine.daily_measure(data)["score"],round(expected,2))
        data[-1][2]=999
        self.assertEqual(engine.daily_measure(data)["score"],round(expected,2))
        self.assertEqual(engine.daily_measure(rows())["score"],50)
        self.assertNotIn("model",engine.measure(data))

    @patch.object(feed.time,"sleep")
    @patch.object(feed,"slow")
    def test_worker_refresh_same_end_with_changed_model_and_early_crash(self,slow,sleep):
        worker=Mock(wraps=bot)
        worker.save_state=Mock()
        api=Mock()
        api.send.return_value=True
        data=rows(0,T-120)[-4:]
        data[-1][4]=184
        api.crypto.return_value=data
        slow.side_effect=lambda a,m,c,u,target,end,now: bar(55,end)
        s=bot.empty_state()
        self.assertEqual(feed.scan([ENTRY],api,s,NOW,worker),(1,0))
        self.assertEqual(feed.scan([ENTRY],api,s,NOW,worker),(0,0))
        self.assertEqual(api.send.call_count,1)
        s["trend"]["crypto:KRW-BTC"].pop("model")
        self.assertEqual(feed.scan([ENTRY],api,s,NOW,worker),(0,0))
        self.assertEqual(slow.call_count,4)


class MessageContext(unittest.TestCase):
    def test_history_skips_missing_and_reset(self):
        history=[[T+i*86400,s] for i,s in enumerate([30,18,45,11,17])]
        self.assertEqual(engine.score_flow({"history":history},T+5*86400,34,False),
                         "흐름  30 → 18 → 45 → 11 → 17 → 34")
        del history[2]
        self.assertNotIn("45",engine.score_flow({"history":history},T+5*86400,34,False))
        self.assertIn("대기",engine.score_flow({"history":history},T+5*86400,34,True))
        self.assertEqual(engine.score_flow({"history":[[T,12]]},T+900,17,False),
                         "장중 흐름  12 → 17")

    def test_interpretation_context_preserves_signal(self):
        send=Mock(return_value=True)
        day=engine.daily_measure(rows(-1))
        initial=dict(day,t=T,below=[20,60,120])
        a,_=engine.advance(ENTRY,{"day":initial,"5m":bar(40),"week":bar(15)}, {},T,send)
        next_day=dict(day,t=T+86400,below=[60,120],above=[20],change=4.)
        _,n=engine.advance(ENTRY,{"day":next_day,"5m":bar(80,T+86400),
                                  "week":bar(15)},a,T+86400,send)
        self.assertEqual(n,1)
        text=send.call_args.args[0]
        for token in ["20일선 상향 돌파","흐름","→","역배열","거래량 1.00배","종가",
                      "침체","RSI(14)","💡 단기 반등","중장기 하락세"]:
            self.assertIn(token,text)
        self.assertTrue(send.call_args.kwargs["silent"])
        self.assertIn("<blockquote>단기 반등",bot.telegram_payload("x",text)["text"])


class QuoteAndAttribution(unittest.TestCase):
    def test_quote_only_on_event_and_independent_of_score(self):
        send=Mock(return_value=True)
        quote=Mock(return_value=(63701000,T+903))
        data=rows()
        initial=engine.daily_measure(data)
        a,_=engine.advance(ENTRY,{"day":initial},{},T,send,quote)
        quote.assert_not_called()
        data[-1][0]=T+900
        data[-1][4]=180
        data[-1][3]=180
        b={"day":engine.daily_measure(data)}
        s,n=engine.advance(ENTRY,b,a,T+903,send,quote)
        self.assertEqual(n,1)
        quote.assert_called_once()
        text=send.call_args.args[0]
        self.assertIn("현재가 63,701,000원 · 12/29 19:17 KST",text)
        self.assertIn("종가  180원",text)
        self.assertIn("<b>💰 현재가",bot.telegram_payload("x",text)["text"])
        self.assertNotIn("63701000",json.dumps(s))
        self.assertEqual(engine.advance(ENTRY,b,a,T+903,send,Mock(side_effect=TimeoutError()))[0],s)
        self.assertIn("일봉 종가 180원",send.call_args.args[0])
        self.assertNotIn("현재가 180원",send.call_args.args[0])

    def test_quote_source_validation(self):
        api=Mock()
        result=api.http.get.return_value
        trade=dict(market="KRW-BTC",trade_price=70123,trade_timestamp=(T-1)*1000)
        result.json.return_value=[trade]
        self.assertEqual(feed.latest_quote(api,"crypto","KRW-BTC",None,NOW),(70123,T-1))
        for stamp in (T-121,T+120):
            trade["trade_timestamp"]=stamp*1000
            self.assertIsNone(feed.latest_quote(api,"crypto","KRW-BTC",None,NOW))
        self.assertIsNone(feed.latest_quote(api,"us","QQQ",None,NOW))
        self.assertIsNone(feed.latest_quote(api,"kr","005930",None,NOW))
        bar_data={"day":dict(bar(t=T-86400),close=100),"5m":dict(bar(),close=115)}
        for q in [(999,T-12),(0,T),(float("nan"),T),None]:
            self.assertIn("5분봉 종가 115원",engine.price_line(ENTRY,bar_data,lambda:q))

    @patch.object(feed.time,"sleep")
    def test_kr_us_times(self,sleep):
        from datetime import timedelta
        api=Mock(kis_base="https://example.invalid")
        api.get_token.return_value="token"
        kr=NOW.replace(hour=1)
        session=(kr-timedelta(hours=1),kr+timedelta(hours=3))
        api.http.get.return_value.json.return_value={"rt_cd":"0","output":[
            {"stck_cntg_hour":"100101","stck_prpr":"77000"},
            {"stck_cntg_hour":"100158","stck_prpr":"77700"}]}
        self.assertEqual(feed.latest_quote(api,"kr","005930",session,kr),(77700,int(kr.timestamp())-2))
        yf=Mock()
        yf.Ticker.return_value.history.return_value.empty=False
        us=NOW.replace(hour=16)
        session=(us-timedelta(hours=1),us+timedelta(hours=3))
        with patch.dict(sys.modules,yfinance=yf):
            for stamp in [pd.Timestamp(us),int(us.timestamp())]:
                yf.Ticker.return_value.get_history_metadata.return_value={
                    "regularMarketPrice":125.25,"regularMarketTime":stamp}
                self.assertEqual(feed.latest_quote(api,"us","QQQ",session,us),(125.25,int(us.timestamp())))

    def test_weighted_why_uses_reference_not_previous_scan(self):
        send=Mock(return_value=True)
        entry=dict(ENTRY,weights=[0,0,0,25,75,0,0])
        def parts(t,day,hour,drop=False):
            return {"day":dict(bar(day,t,change=-8 if drop else 0),factors=[0,0,0,day-50]),
                    "hour":dict(bar(hour,t),factors=[hour-50,0,0,0,0,0])}
        old,_=engine.advance(entry,parts(T,60,40),{},T,send)
        old,_=engine.advance(entry,parts(T+85500,39,59),old,T+85500,send)
        old=json.loads(json.dumps(old))
        state,_=engine.advance(entry,parts(T+86400,40,60,True),old,T+86400,send)
        text=send.call_args.args[0]
        for phrase in ("55 → 45점","▼10","12/29 19:02 대비","일봉 -15.0점 · 60일선 기울기 점수↓",
                       "1시간봉 +5.0점 · 이평선 대비 종가 점수↑"):
            self.assertIn(phrase,text)
        self.assertEqual(state["delta"],-10)
        old.pop("breakdowns")
        engine.advance(entry,parts(T+86400,40,60,True),old,T+86400,send)
        self.assertIn("세부 이력이 없어요",send.call_args.args[0])

    def test_weights_renormalize_and_new_unit_is_not_a_fake_drop(self):
        w=[0,0,0,25,75,0,0]
        before=engine.breakdown({"day":bar(80)})
        after=engine.breakdown({"day":bar(80),"hour":bar(20)})
        self.assertEqual(engine.explain_delta(before,after,w,-15),["• 1시간봉 -15.0점 · 새로 반영"])
        s={}
        for i in range(260):
            t=T+i*900
            s,_=engine.advance(ENTRY,{"hour":bar(50,t)},s,t,Mock())
        self.assertEqual(len(s["breakdowns"]),97)
        self.assertGreater(len(s["history"]),len(s["breakdowns"]))
