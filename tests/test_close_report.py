import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import pandas as pd
import alert_bot_intraday as bot
import close_report as report
import trend_engine as engine
import trend_feed as feed

NOW=datetime(2026,6,1,0,2,tzinfo=timezone.utc)  # Monday and month start
END=int(NOW.timestamp())-120
ENTRY=dict(market="crypto",code="KRW-BTC",profile="crypto",strategy="trend",ma_unit="trend",
           weights=[0,0,0,0,100,0,0],alerts={"crash":"off"})


def sample(unit,target,end):
    freq={"day":"D","week":"7D","month":"MS"}[unit]
    frame=pd.DataFrame(dict(open=198.,high=204.,low=196.,close=200.,volume=90.),
                       index=pd.date_range(end=target,periods=132,freq=freq))
    return feed.closed_measure(frame,unit,target,end)


class CloseReports(unittest.TestCase):
    def test_flat_integer_score_can_still_cross_ma(self):
        rows=[[i,100,130,70,100,50] for i in range(130)]
        rows[-2][4],rows[-1][4]=99.9,100.1
        report_data=report.summarize(rows,"day")
        self.assertEqual(report_data["scores"][-2:],[50,50])
        self.assertIn("20일선 회복",report_data["why"])

    def test_last_five_confirmed_exclude_intraperiod(self):
        for u,(periods,lags,suffix) in report.HORIZONS.items():
            rows=[[i,100,110,90,100,50] for i in range(140)]
            for i in range(5):
                rows[-5+i][4]=100+2*i
            rows[-1][4]=110
            x=report.summarize(rows,u)
            self.assertEqual(len(x["scores"]),5)
            self.assertEqual(list(x["means"]),list(map(str,periods)))
            self.assertTrue(x["why"])
            if u=="day":
                self.assertEqual(x["scores"],[round(engine.daily_measure(rows[:n])["score"])
                                               for n in range(136,141)])
            self.assertEqual(report.summarize(rows[:10],u)["scores"],[])
            frame=pd.DataFrame([row[1:] for row in rows],columns=["open","high","low","close","volume"],
                              index=pd.date_range(end="2026-06-01",periods=140,
                                                  freq={"day":"D","week":"7D","month":"MS"}[u]))
            target=frame.index[-2].date()
            frame.iloc[-1,3]=10000
            closed=feed.closed_measure(frame,u,target,END)
            self.assertEqual(closed["close"],106)
            self.assertEqual(closed["report"],report.summarize(rows[:-1],u))

    @patch.object(feed,"slow")
    def test_actual_scan_cold_start_same_close_retry_and_dedupe(self,slow):
        slow.side_effect=lambda api,m,c,u,target,end,now: sample(u,target,end)
        api=Mock()
        api.send.side_effect=[False,True]
        worker=Mock(wraps=bot)
        worker.now_utc.return_value=NOW
        worker.save_state=Mock()
        api.http.get.return_value.json.return_value=[dict(market="KRW-BTC",trade_price=201,
                                                          trade_timestamp=(END+120)*1000)]
        entries=[ENTRY,dict(ENTRY,code="KRW-ETH")]
        state=bot.empty_state()
        def scan(now):
            return feed.scan(entries,api,state,now,worker)
        self.assertEqual(scan(NOW-timedelta(seconds=40)),(0,0))  # 80s still in grace period
        api.send.assert_not_called()
        api.http.get.assert_not_called()
        self.assertEqual(scan(NOW),(0,1))
        state=json.loads(json.dumps(state))
        self.assertEqual(scan(NOW),(1,0))
        self.assertEqual(scan(NOW),(0,0))
        self.assertEqual(api.send.call_count,2)
        self.assertTrue(api.send.call_args.kwargs["silent"])
        text=api.send.call_args.args[0]
        self.assertIn("06/01 09:00 KST",text)
        self.assertIn("현재가 201원",text)
        self.assertIn("KRW-ETH",text)
        for unit in ("일봉","주봉","월봉"):
            self.assertEqual(text.count(unit+"  50 → 50 → 50 → 50 → 50"),2)
        self.assertIn("120일",text)
        self.assertIn("26주",text)
        self.assertIn("12개월",text)
        self.assertEqual(slow.call_count,12)
        for item in state["trend"].values():
            self.assertEqual(item["reported"],dict.fromkeys(report.HORIZONS,END))
            self.assertEqual(list(item["signal"]["parts"]),["day"])

    def test_stock_exchange_early_close(self):
        import exchange_calendars as xc
        for market,exchange,when in (("us","XNYS","2026-11-27T18:02:00+00:00"),
                                     ("kr","XKRX","2026-11-30T06:32:00+00:00")):
            now=datetime.fromisoformat(when)
            targets=feed.closed_periods(now,market,xc.get_calendar(exchange))
            end=int(now.timestamp())-120
            self.assertEqual(targets["day"][1],end)
            self.assertEqual(targets["week" if market=="us" else "month"][1],end)

    def test_mode_and_data_failure(self):
        targets=feed.closed_periods(NOW,"crypto",None)
        cursors=dict.fromkeys(report.HORIZONS,END-600)
        modes=dict(engine.MODES,close_day="off",close_week="sound")
        parts={u:sample(u,*targets[u]) for u in targets}
        parts["month"]["t"]-=86400
        self.assertEqual(report.due(cursors,parts,targets,modes,END+120),{(END,"sound"):["week"]})
        self.assertEqual(cursors["day"],END)
        self.assertLess(cursors["month"],END)
        parts["month"]["t"]=END
        self.assertEqual(report.due(cursors,parts,targets,modes,END+120),
                         {(END,"sound"):["week"],(END,"silent"):["month"]})
        send=Mock(return_value=True)
        report.dispatch({("us",END,"sound"):[("NVDA",cursors,["week"])]},send,Mock(),Mock())
        self.assertFalse(send.call_args.kwargs["silent"])
        self.assertEqual(cursors["week"],END)

    def test_chunk_checkpoints_only_for_success(self):
        cursors=[{} for _ in range(4)]
        batches={("us",END,"silent"):[("X"*1600,c,["day"]) for c in cursors]}
        send=Mock(side_effect=[True,False])
        checkpoint=Mock()
        self.assertEqual(report.dispatch(batches,send,checkpoint,Mock()),(1,1))
        self.assertEqual(cursors,[{"day":END},{"day":END},{},{}])
        checkpoint.assert_called_once()
