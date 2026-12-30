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
        self.assertEqual(engine.advance(e,b,{},T+600,send)[1],0)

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
