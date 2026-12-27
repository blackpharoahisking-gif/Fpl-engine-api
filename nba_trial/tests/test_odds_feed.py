"""Safety and schema tests for optional The Odds API bookmaker adapter."""
from __future__ import annotations
import json
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import patch
from nba_trial.dashboard import odds_feed as feed

UTC = timezone.utc

class FakeResponse:
    headers = {"x-requests-remaining":"499"}
    def __enter__(self): return self
    def __exit__(self, *args): return False
    def read(self): return json.dumps(self.events).encode("utf-8")
    def __init__(self, events): self.events = events

class OddsFeedTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 14, 20, 0, tzinfo=UTC)
        self.forecast = {
            "game_id":"401910104",
            "home":"Charlotte Hornets",
            "away":"Toronto Raptors",
            "tipoff_utc":feed.iso(self.now + timedelta(hours=4))
        }
        self.event = {
            "id":"odds-x123", "commence_time":self.forecast["tipoff_utc"],
            "home_team":"Charlotte Hornets","away_team":"Toronto Raptors",
            "bookmakers":[{
                "key":"examplebook","title":"Example Book",
                "markets":[{
                    "key":"h2h","last_update":feed.iso(self.now - timedelta(minutes=2)),
                    "outcomes":[{"name":"Charlotte Hornets","price":-145},
                                {"name":"Toronto Raptors","price":125}]
                }]
            }]
        }

    def test_teams_prices_timestamps_and_source(self):
        result = feed.parse_events([self.event],[self.forecast],self.now)
        self.assertEqual(len(result),1)
        price = result[0]["bookmakers"][0]
        self.assertEqual(price["home_american"],-145)
        self.assertEqual(price["away_american"],125)
        self.assertIn("market_updated_at_utc", price)

    def test_wrong_or_ambiguous_event_dropped(self):
        self.assertFalse(feed.parse_events([], [self.forecast], self.now))
        self.assertFalse(feed.parse_events([self.event,self.event], [self.forecast], self.now))
        swapped = dict(self.event,home_team=self.event["away_team"],away_team=self.event["home_team"])
        self.assertFalse(feed.parse_events([swapped], [self.forecast], self.now))

    def test_incomplete_or_live_odds_not_accepted(self):
        no_away = dict(self.event,bookmakers=[dict(self.event["bookmakers"][0],markets=[
            dict(self.event["bookmakers"][0]["markets"][0],outcomes=[
                {"name":"Charlotte Hornets","price":-145}])])])
        self.assertFalse(feed.parse_events([no_away],[self.forecast],self.now))
        after_tip = dict(self.forecast,tipoff_utc=feed.iso(self.now-timedelta(minutes=1)))
        self.assertFalse(feed.parse_events([self.event],[after_tip],self.now))

    def test_quota_guard_and_no_secret_in_output(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            p = root/"data.json"
            out = root/"odds.json"
            p.write_text(json.dumps({"games":[self.forecast]}),encoding="utf-8")
            calls = []
            def opener(request, timeout):
                calls.append(1)
                self.assertTrue(request.full_url.startswith(feed.ODDS_URL))
                return FakeResponse([self.event])
            with patch.object(feed,"PREDICTIONS",p),patch.object(feed,"DEST",out),patch.object(feed,"EVIDENCE_DIR",root/"evidence"):
                result=feed.publish(now=self.now,key="VERY_SECRET_TEST_KEY",opener=opener)
                self.assertEqual(result["status"],"ok")
                self.assertEqual(len(calls),1)
                evidence=list((root/"evidence").glob("[0-9]*.json"))
                self.assertEqual(len(evidence),1)
                self.assertEqual(json.loads((root/"evidence"/"index.json").read_text())["snapshot_count"],1)
                self.assertEqual(json.loads(evidence[0].read_text())["retrieved_at_utc"],feed.iso(self.now))
                self.assertNotIn("VERY_SECRET_TEST_KEY",evidence[0].read_text())
                self.assertNotIn("VERY_SECRET_TEST_KEY",out.read_text())
                result=feed.publish(now=self.now+timedelta(minutes=20),key="VERY_SECRET_TEST_KEY",opener=opener)
                self.assertEqual(result["status"],"cached")
                self.assertEqual(len(calls),1)

    def test_strict_market_timestamp_guards(self):
        for updated in (None, feed.iso(self.now + timedelta(seconds=1)),
                        feed.iso(self.now - timedelta(minutes=31))):
            book = self.event["bookmakers"][0]
            market = dict(book["markets"][0], last_update=updated)
            altered = dict(self.event, bookmakers=[dict(book, markets=[market])])
            self.assertFalse(feed.parse_events([altered], [self.forecast], self.now))
        past = dict(self.forecast, tipoff_utc=feed.iso(self.now - timedelta(minutes=1)))
        delayed = dict(self.event, commence_time=feed.iso(self.now + timedelta(hours=1)))
        self.assertFalse(feed.parse_events([delayed], [past], self.now))
        duplicate = dict(self.event, bookmakers=self.event["bookmakers"] * 2)
        self.assertEqual(len(feed.parse_events([duplicate],[self.forecast],self.now)[0]["bookmakers"]),1)

    def test_write_once_evidence_and_rotating_view_independent(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(feed,"EVIDENCE_DIR",Path(folder)):
            snap = {"status":"ok","games":[{"game_id":"test"}]}
            self.assertTrue(feed.archive_snapshot(snap,self.now))
            self.assertFalse(feed.archive_snapshot(snap,self.now))
            with self.assertRaises(ValueError):
                feed.archive_snapshot(dict(snap, region="changed"),self.now)
            self.assertEqual(len(list(Path(folder).glob("*.json"))),1)

    def test_unconfigured_is_explicit_and_no_fake_odds(self):
        with tempfile.TemporaryDirectory() as folder:
            out=Path(folder)/"odds.json"
            with patch.object(feed,"DEST",out):
                self.assertEqual(feed.publish(now=self.now,key="")["status"],"not_configured")
                raw=json.loads(out.read_text())
                self.assertEqual(raw["games"],[])
                self.assertEqual(raw["status"],"not_configured")

if __name__=="__main__":
    unittest.main()
