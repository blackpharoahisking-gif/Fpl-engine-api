import json
import math
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from nba_trial import pipeline as p

UTC=timezone.utc

def fake_summary(game):
    items=[{'name':'fieldGoalsMade-fieldGoalsAttempted','displayValue':'42-88'},
           {'name':'threePointFieldGoalsMade-threePointFieldGoalsAttempted','displayValue':'14-39'},
           {'name':'freeThrowsMade-freeThrowsAttempted','displayValue':'20-25'},
           {'name':'offensiveRebounds','displayValue':'12'},
           {'name':'defensiveRebounds','displayValue':'34'},
           {'name':'turnovers','displayValue':'13'}]
    athletes=[{'stats':['32','3-7','1-2','2-2','1','4','5','4','0','1','2','0','9']} for i in range(5)]
    return {'boxscore':{'teams':[{'team':{'id':game['home_id']},'statistics':items},
                                 {'team':{'id':game['away_id']},'statistics':items}],
                        'players':[{'statistics':[{'labels':['MIN','FG','3PT','FT','OREB','DREB','REB','AST','STL','BLK','TO','PF','PTS'],'athletes':athletes}]},
                                   {'statistics':[{'labels':['MIN','FG','3PT','FT','OREB','DREB','REB','AST','STL','BLK','TO','PF','PTS'],'athletes':athletes}]}]},
            'header':{'competitions':[{'competitors':[{'team':{'id':game['home_id']},'score':game['home_score']},
                                                     {'team':{'id':game['away_id']},'score':game['away_score']}]}]}}

def league_history():
    # Thirty teams, each with 12 past games. Synthetic strictly for unit testing.
    hist={}
    ref=datetime(2026,12,1,tzinfo=UTC)
    for day in range(12):
        for i in range(15):
            j=(i+day*2)%30
            k=(j+15)%30
            gid=f'd{day:02d}g{i:02d}'
            def st(team):
                return {'fgm':37+(team%9), 'fga':82+(team%7),
                        'tpm':8+(team%5), 'tpa':29+(team%8),
                        'ftm':14+(team%5), 'fta':18+(team%6),
                        'orb':9+(team%5), 'drb':29+(team%6), 'tov':10+(team%6)}
            hist[gid]={'game_id':gid,'home_id':str(j),'away_id':str(k),
                       'tipoff_utc':p.iso(ref+timedelta(days=day)),
                       'fetched_at_utc':p.iso(ref+timedelta(days=day,hours=3)),
                       'home_score':98+j%17,'away_score':98+k%13,
                       'team_stats':{str(j):st(j),str(k):st(k)},
                       'source_sha256':'dummytest'}
    return hist

class NBAProspectiveTests(unittest.TestCase):
    def test_fixed_sigmoid(self):
        self.assertAlmostEqual(p.sigmoid(0),.5)
        self.assertAlmostEqual(p.sigmoid(.07250),.518116,places=5)
        self.assertEqual(p.COEFFICIENTS['v3_shot'],(.07156,.44626,.63627,.034))

    def test_parse_summary_rejects_missing_player_lines(self):
        g={'home_id':'1','away_id':'2','home':'A','away':'B','game_id':'9',
           'tipoff_utc':'2026-12-10T20:00:00Z','home_score':120,'away_score':110,'is_final':True}
        raw=fake_summary(g)
        b=p.parse_boxscore(raw,g,datetime(2026,12,11,tzinfo=UTC))
        self.assertTrue(b['verified']);self.assertEqual(b['team_stats']['1']['tpa'],39)
        raw['boxscore']['players'][0]['statistics'][0]['athletes']=[]
        with self.assertRaises(ValueError):p.parse_boxscore(raw,g,datetime.now(UTC))
        raw=fake_summary(g);raw['header']['competitions'][0]['competitors'][0]['score']=99
        with self.assertRaises(ValueError):p.parse_boxscore(raw,g,datetime.now(UTC))

    def test_30_team_models_deterministic(self):
        hist=league_history()
        a,b=p.compute_probabilities(hist,'0','15')
        a2,b2=p.compute_probabilities(hist,'0','15')
        self.assertEqual(a,a2)
        self.assertEqual(a.keys(),p.COEFFICIENTS.keys())
        self.assertTrue(all(0<x<1 for x in a.values()))
        self.assertEqual(b['total_prior_games'],180)
        self.assertTrue(-1000<b['shot_interaction']<1000)

    def test_bootstrap_intervals_are_seeded_and_sample_gated(self):
        self.assertIsNone(p.paired_bootstrap_ci([.1]*19))
        ci=p.paired_bootstrap_ci([.1,-.2]*25)
        self.assertEqual(ci,p.paired_bootstrap_ci([.1,-.2]*25))
        self.assertLess(ci[0],ci[1])

    def test_no_forecast_after_tipoff_and_immutable(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'test.json'
            self.assertTrue(p.atomic_new_json(path,{'probability_home':.4}))
            self.assertFalse(p.atomic_new_json(path,{'probability_home':.9}))
            self.assertEqual(json.loads(path.read_text())['probability_home'],.4)
        game={'tipoff_utc':'2026-12-15T01:00:00Z'}
        self.assertTrue(p.eligible_timestamp(game,datetime(2026,12,14,20,tzinfo=UTC)))
        self.assertFalse(p.eligible_timestamp(game,datetime(2026,12,15,1,tzinfo=UTC)))
        self.assertFalse(p.eligible_timestamp(game,datetime(2026,12,15,0,58,tzinfo=UTC)))

    def test_results_scoring_and_brier_are_reproducible(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(p, 'ROOT', Path(tmp)):
                hist=league_history()
                game={'game_id':'888888','tipoff_utc':'2026-12-15T01:00:00Z',
                      'home_id':'0','away_id':'15','home':'A','away':'B',
                      'schedule_url':'https://example.org/schedule',
                      'home_score':110,'away_score':103,'is_final':True}
                f=p.forecast_new(game,hist,datetime(2026,12,14,20,tzinfo=UTC),save=True)
                self.assertTrue(p.validated_forecast(f))
                box={'game_id':game['game_id'],'home_score':110,'away_score':103,
                     'source_url':'https://example.org/verified-box'}
                p.atomic_new_json(p.ROOT/'boxes'/'888888.json',box)
                self.assertEqual(p.record_outcomes({'888888':game}),1)
                self.assertEqual(p.record_outcomes({'888888':game}),0)
                m=p.metrics()
                self.assertEqual(m['eligible_completed_games'],1)
                self.assertEqual(p.metrics(limit=1)['eligible_completed_games'],1)
                self.assertEqual(p.metrics(limit=0)['eligible_completed_games'],0)
                for model in p.COEFFICIENTS:
                    self.assertEqual(m['models'][model]['n'],1)
                    self.assertAlmostEqual(m['models'][model]['brier'],
                                           (f['probability_home'][model]-1)**2)
                    self.assertGreater(m['models'][model]['log_loss'],0)
                self.assertIn('v3_shot',m['paired'])

    def test_source_does_not_allow_post_game_box(self):
        hist=league_history()
        game={'game_id':'testgame','tipoff_utc':'2026-12-15T01:00:00Z',
              'home_id':'0','away_id':'15','home':'A','away':'B','schedule_url':'source'}
        pre=datetime(2026,12,14,20,tzinfo=UTC)
        f=p.forecast_new(game,hist,pre,save=False)
        self.assertTrue(p.validated_forecast(f))
        self.assertEqual(len(f['input_box_ids_and_hashes']),len(hist))
        self.assertTrue(all(0<v<1 for v in f['probability_home'].values()))
        hist['bad']={'tipoff_utc':'2026-12-15T02:00:00Z','fetched_at_utc':'2026-12-15T03:00:00Z'}
        with self.assertRaises(ValueError):p.forecast_new(game,hist,pre,save=False)


    def _reconciliation_fixture(self, gid, shift=17, capture_lead=120):
        tip=datetime(2026,12,15,1,tzinfo=UTC)
        game={'game_id':gid,'tipoff_utc':p.iso(tip),'home_id':'0','away_id':'15',
              'home':'A','away':'B','schedule_url':'source',
              'home_score':103,'away_score':110,'is_final':True}
        f=p.forecast_new(game,league_history(),tip-timedelta(minutes=capture_lead),save=True)
        game['tipoff_utc']=p.iso(tip+timedelta(minutes=shift))
        box=p.parse_boxscore(fake_summary(game),game,tip+timedelta(hours=4))
        p.atomic_new_json(p.ROOT/'boxes'/f'{gid}.json',box)
        return game,f

    def test_verified_tipoff_shift_preserves_forecast_and_scores_loss(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(p,'ROOT',Path(tmp)):
            game,f=self._reconciliation_fixture('shift')
            path=p.ROOT/'forecasts'/'shift.json'
            before=path.read_bytes()
            evidence={'commit':'test-commit','committed_at_utc':'2026-12-14T23:01:00Z'}
            with patch.object(p,'forecast_commit_evidence',return_value=evidence) as proof:
                warnings=[]
                self.assertEqual(p.record_outcomes({'shift':game},warnings),1)
                self.assertEqual(warnings,[])
                self.assertEqual(proof.call_args.args[2],p.dt(f['tipoff_utc'])-timedelta(minutes=5))
                self.assertEqual(p.record_outcomes({'shift':game},warnings),0)
                self.assertEqual(proof.call_count,1)
            self.assertEqual(path.read_bytes(),before)
            out=p.read_json_folder('outcomes')['shift']
            self.assertEqual(out['home_win'],0)
            self.assertEqual(out['forecast_sha256'],p.sha_obj(f))
            self.assertEqual(out['tipoff_reconciliation']['original_tipoff_utc'],f['tipoff_utc'])
            self.assertEqual(out['tipoff_reconciliation']['revised_tipoff_utc'],game['tipoff_utc'])
            self.assertEqual(p.metrics()['eligible_completed_games'],1)

    def test_conflicts_quarantined_without_blocking_other_games(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(p,'ROOT',Path(tmp)):
            late,_=self._reconciliation_fixture('late',shift=-17,capture_lead=10)
            large,_=self._reconciliation_fixture('large',shift=31)
            wrong,_=self._reconciliation_fixture('wrong')
            wrong['home_id'],wrong['away_id']=wrong['away_id'],wrong['home_id']
            unproven,_=self._reconciliation_fixture('unproven')
            valid,_=self._reconciliation_fixture('valid',shift=0)
            warnings=[]
            with patch.object(p,'forecast_commit_evidence',return_value=None):
                self.assertEqual(p.record_outcomes({g['game_id']:g for g in
                    (late,large,wrong,unproven,valid)},warnings),1)
            self.assertEqual(set(p.read_json_folder('outcomes')),{'valid'})
            self.assertEqual(len(warnings),4)
            self.assertTrue(all('quarantined' in w for w in warnings))

    def test_shift_requires_matching_verified_box(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(p,'ROOT',Path(tmp)):
            game,_=self._reconciliation_fixture('badbox')
            path=p.ROOT/'boxes'/'badbox.json'
            box=json.loads(path.read_text())
            box['tipoff_utc']='2026-12-15T01:00:00Z'
            path.write_text(json.dumps(box))
            warnings=[]
            with patch.object(p,'forecast_commit_evidence') as proof:
                self.assertEqual(p.record_outcomes({'badbox':game},warnings),0)
                proof.assert_not_called()
            self.assertIn('verified box',warnings[0])

    def test_git_commit_evidence_requires_unchanged_pretip_record(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(p,'ROOT',Path(tmp)/'nba_trial'/'data'):
            game,f=self._reconciliation_fixture('proof')
            cutoff=p.dt(f['tipoff_utc'])-timedelta(minutes=5)
            f['captured_at_utc']='2026-12-14T23:00:00.123456Z'
            content=json.dumps(f)
            for stamp,expected in [('2026-12-14T23:00:00+00:00',True),
                                   ('2026-12-14T22:59:59+00:00',False),
                                   ('2026-12-15T00:56:00+00:00',False)]:
                with patch.object(p.subprocess,'check_output',side_effect=[
                    'false',content,'abc\t'+stamp,content]):
                    self.assertEqual(bool(p.forecast_commit_evidence('proof',f,cutoff)),expected)
            with patch.object(p.subprocess,'check_output',side_effect=['false',content,
                    'abc\t2026-12-14T23:01:00+00:00',json.dumps({'changed':True})]):
                self.assertIsNone(p.forecast_commit_evidence('proof',f,cutoff))

if __name__=='__main__': unittest.main()