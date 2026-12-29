from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
import json,tempfile,unittest
from nba_trial.research import v4_disagreement as v

class V4Tests(unittest.TestCase):
    def setUp(self):
        self.protocol=json.loads(v.PROTOCOL.read_text())
        self.start=datetime(2026,12,29,11,tzinfo=timezone.utc)
        self.now=self.start+timedelta(minutes=30)
        self.f={"game_id":"123456","home":"Home","away":"Away","tipoff_utc":v.iso(self.start+timedelta(hours=3)),
                "captured_at_utc":v.iso(self.start-timedelta(hours=1)),"probability_home":{"v3_recency":.55}}
        self.q={"bookmaker":"DraftKings","bookmaker_key":"espn:100","evidence_class":v.CLASS,"market_updated_at_utc":None,
                "retrieved_at_utc":v.iso(self.start+timedelta(minutes=5)),
                "home_american":-250,"away_american":200,"home_spread":-7.5,"away_spread":7.5,
                "home_spread_american":-110,"away_spread_american":-110}
        self.g={k:self.f[k] for k in ("game_id","home","away","tipoff_utc")}
        self.g.update(retrieved_at_utc=self.q["retrieved_at_utc"],response_sha256="a"*64,
                      source_url="https://sports.core.api.espn.com/v2/sports/basketball/leagues/nba/events/123456/competitions/123456/odds",bookmakers=[self.q])
        self.snap={"source":v.SOURCE,"evidence_class":v.CLASS,"status":"ok"}
        self.ev={"committed_at_utc":v.iso(self.start+timedelta(minutes=6))}
    def test_positive_range_and_price(self):
        r=v.decision_core(self.f,self.q,self.protocol)
        self.assertTrue(r["primary"]);self.assertEqual(r["side"],"away");self.assertEqual(r["handicap"],7.5)
        self.assertFalse(r["negative_shadow"])
        self.assertFalse(v.decision_core(self.f,dict(self.q,away_spread_american=-200),self.protocol)["primary"])
    def test_negative_shadow_and_no_selection(self):
        f=dict(self.f,probability_home={"v3_recency":.98})
        r=v.decision_core(f,self.q,self.protocol)
        self.assertFalse(r["primary"]);self.assertTrue(r["negative_shadow"])
        r=v.decision_core(self.f,dict(self.q,home_spread=-1.5,away_spread=1.5),self.protocol)
        self.assertFalse(r["primary"]);self.assertFalse(r["negative_shadow"])
    def test_valid_source_and_pretip_cutoffs(self):
        def check(g=self.g,now=self.now,ev=self.ev,start=self.start,snap=self.snap):
            return v.valid_quote(snap,g,self.f,self.protocol,start,now,ev)
        self.assertEqual(check(),self.q)
        self.assertIsNone(check(start=self.now))
        self.assertIsNone(check(now=self.start+timedelta(hours=2)))
        self.assertIsNone(check(now=self.start+timedelta(hours=3)))
        self.assertIsNone(check(ev={"committed_at_utc":v.iso(self.now+timedelta(seconds=1))}))
        self.assertIsNone(check(g=dict(self.g,away="Wrong")))
        self.assertIsNone(check(snap=dict(self.snap,source="Example Book")))
        self.assertIsNone(check(g=dict(self.g,bookmakers=[dict(self.q,market_updated_at_utc="fake")])))
    def test_spread_push_and_matched_moneyline(self):
        r={**v.decision_core(self.f,dict(self.q,home_spread=-8,away_spread=8),self.protocol),
           "game_id":"123456","tipoff_utc":self.f["tipoff_utc"]}
        settled=v.settle(r,{"home_score":108,"away_score":100})
        self.assertEqual(settled["spread_return"],0)
        self.assertEqual(settled["same_team_moneyline_return"],-1)
        self.assertAlmostEqual(settled["model_winner_moneyline_return"],.4)
        report=v.group([settled]);self.assertEqual(report["strategies"]["spread_return"]["pushes"],1)
        self.assertIsNone(report["strategies"]["spread_return"]["hit_rate_ex_push"])
        self.assertIsNone(report["spread_minus_model_ml_paired_roi_ci95"])
    def test_no_false_uncertainty_and_fixed_threshold(self):
        self.assertIsNone(v.cluster_ci([{"slate":"a","x":1}]*100,"x"))
        rows=[{"slate":str(i//2),"x":.5} for i in range(20)]
        self.assertEqual(v.cluster_ci(rows,"x"),[.5,.5])
        self.assertEqual(self.protocol["minimum_disagreement_points"],3)
    def test_write_once_uses_existing_pipeline_primitive(self):
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder)/"decision.json"
            self.assertTrue(v.p.atomic_new_json(p,{"primary":False}))
            self.assertFalse(v.p.atomic_new_json(p,{"primary":True}))
            self.assertFalse(json.loads(p.read_text())["primary"])

if __name__=="__main__":unittest.main()
