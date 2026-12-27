from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
import json
import tempfile
import unittest
from nba_trial.dashboard import espn_odds_feed as feed

class ESPNKeylessTests(unittest.TestCase):
    def setUp(self):
        self.now=datetime(2026,12,27,13,tzinfo=timezone.utc)
        self.g={"game_id":"401910195","home_id":"10","away_id":"25","home":"Houston Rockets",
                "away":"Oklahoma City Thunder","tipoff_utc":feed.base.iso(self.now+timedelta(hours=7))}
        def obj(t,ml,sp,price):
            return {"team":{"$ref":"https://sports.core.api.espn.com/v2/sports/basketball/leagues/nba/seasons/2027/teams/"+t},
                    "current":{"moneyLine":{"american":ml},"pointSpread":{"american":sp},"spread":{"american":price}},
                    "open":{"moneyLine":{"american":"-999"}}}
        self.item={"$ref":feed.endpoint(self.g["game_id"])+"/100","provider":{"id":"100","name":"DraftKings"},
                   "homeTeamOdds":obj("10","-1040","-16.5","-106"),"awayTeamOdds":obj("25","+670","+16.5","-114"),
                   "current":{"total":{"american":"219.5"},"over":{"american":"-110"},"under":{"american":"-110"}}}
    def parse(self,item=None,now=None,game=None):
        return feed.parse_game({"items":[self.item if item is None else item]},game or self.g,now or self.now,
                               feed.endpoint(self.g["game_id"]),"example")
    def test_current_markets_and_timestamp_honesty(self):
        q=self.parse()["bookmakers"][0]
        self.assertEqual((q["home_american"],q["away_american"]),(-1040,670))
        self.assertEqual((q["home_spread"],q["away_spread"]),(-16.5,16.5))
        self.assertEqual((q["total"],q["over_american"],q["under_american"]),(219.5,-110,-110))
        self.assertIsNone(q["market_updated_at_utc"])
        self.assertEqual(q["evidence_class"],feed.EVIDENCE)
    def test_wrong_teams_wrong_event_or_late_dropped(self):
        self.assertIsNone(self.parse(dict(self.item,homeTeamOdds=self.item["awayTeamOdds"])))
        self.assertIsNone(self.parse(dict(self.item,**{"$ref":feed.endpoint("123")+"/100"})))
        self.assertIsNone(self.parse(now=self.now+timedelta(hours=7)))
    def test_open_not_used_as_current_and_bad_spread_excluded(self):
        h=dict(self.item["homeTeamOdds"],current={"pointSpread":{"american":"+16.5"},"spread":{"american":"-106"}})
        q=self.parse(dict(self.item,homeTeamOdds=h))["bookmakers"][0]
        self.assertNotIn("home_american",q)
        self.assertNotIn("home_spread",q)
        self.assertEqual(q["total"],219.5)
    def test_write_once_and_keyless_publish(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder); fd=root/"forecasts"; fd.mkdir()
            (fd/(self.g["game_id"]+".json")).write_text(json.dumps(self.g))
            p=root/"data.json";p.write_text(json.dumps({"games":[self.g]}))
            sch=root/"schedule.json";sch.write_text(json.dumps({self.g["game_id"]:dict(self.g,is_final=False)}))
            dest=root/"odds.json"; ev=root/"snapshots"
            calls=[]
            def fetcher(url):
                calls.append(url)
                return json.dumps({"items":[self.item]}).encode()
            with patch.object(feed,"FORECASTS",fd),patch.object(feed,"SCHEDULE",sch),patch.object(feed.base,"PREDICTIONS",p),patch.object(feed.base,"DEST",dest),patch.object(feed.base,"EVIDENCE_DIR",ev):
                self.assertEqual(feed.publish(now=self.now,fetcher=fetcher)["status"],"ok")
                self.assertEqual(len(calls),1)
                self.assertEqual(len(list(ev.glob("[0-9]*.json"))),1)
                self.assertEqual(feed.publish(now=self.now+timedelta(minutes=20),fetcher=fetcher)["status"],"cached")
                self.assertEqual(len(calls),1)
    def test_provider_missing_fails_closed(self):
        self.assertIsNone(self.parse(dict(self.item,provider={})))
    def test_quarantines_bad_schedule_and_final(self):
        with tempfile.TemporaryDirectory() as folder:
            fd=Path(folder)
            (fd/(self.g["game_id"]+".json")).write_text(json.dumps(self.g))
            with patch.object(feed,"FORECASTS",fd):
                self.assertEqual(feed.eligible_games({"games":[self.g]}, {self.g["game_id"]:dict(self.g,is_final=True)},self.now),[])
                self.assertEqual(feed.eligible_games({"games":[self.g]}, {self.g["game_id"]:dict(self.g,is_final=False,away_id="99")},self.now),[])

if __name__=="__main__": unittest.main()
