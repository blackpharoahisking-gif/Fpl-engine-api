"""Immutable prospective NBA 300-game forecasting trial.

ESPN scoreboard and summary feeds supply scheduled games and verified completed
team/player box scores.  The program NEVER backdates or overwrites forecasts.
Run repeatedly in GitHub Actions with repo contents:write and concurrency=1.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import statistics
import subprocess
import sys
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

BASE = 'https://site.api.espn.com/apis/site/v2/sports/basketball/nba'
TZ = ZoneInfo('America/St_Lucia')
ET = ZoneInfo('America/New_York')
ROOT = Path(__file__).resolve().parent / 'data'
SEASON_START = date(2026, 10, 20)
ELIGIBLE_FROM = datetime(2026, 12, 3, 0, tzinfo=TZ).astimezone(timezone.utc)
N_TARGET = 300
EARLIEST_LEAD_MIN = 5  # require timestamp at least five minutes before tipoff
FORECAST_WINDOW_H = 18
FACTORS = [('off_efg', .20), ('off_tov', -.125), ('off_orb', .10),
           ('off_ftr', .075), ('opp_efg', -.20), ('opp_tov', .125),
           ('def_reb', .10), ('opp_ftr', -.075)]
COEFFICIENTS = {
    'v2': (0.07250, 0.78995),
    'v3_recency': (0.07451, 0.30834, 0.51456),
    'v3_shot': (0.07156, 0.44626, 0.63627, 0.03400),
}
SOURCE_VERSION = 'nba-trial-2026-v1-frozen-operational-definitions'


def now_utc():
    return datetime.now(timezone.utc)


def iso(d):
    return d.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


def dt(s):
    return datetime.fromisoformat(s.replace('Z', '+00:00')).astimezone(timezone.utc)


def sha_obj(x):
    return hashlib.sha256(json.dumps(x, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def atomic_new_json(path, obj):
    """Write-once. Refuse to change existing game evidence, even in later runs."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False) + '\n'
    try:
        with path.open('x', encoding='utf-8') as f:
            f.write(text)
        return True
    except FileExistsError:
        return False


def fetch_json(endpoint, params, retry=3):
    url = BASE + '/' + endpoint + '?' + urlencode(params)
    for attempt in range(retry):
        try:
            req = Request(url, headers={'User-Agent': 'NBA-Trial-Prospective/1.0', 'Accept': 'application/json'})
            with urlopen(req, timeout=25) as res:
                body = res.read()
            obj = json.loads(body)
            return obj, url
        except (URLError, HTTPError, TimeoutError, json.JSONDecodeError) as ex:
            if attempt + 1 == retry:
                raise RuntimeError(f'{url}: {ex}') from ex
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(url)


def valid_game(e):
    """NBA regular-season events only; NBA Cup final is excluded by season type."""
    season = e.get('season') or {}
    # ESPN's regular season is seasontype 2. Require explicit confirmation.
    return str(season.get('type')) == '2'


def parse_schedule(data):
    games = {}
    for e in data.get('events') or []:
        if not valid_game(e):
            continue
        comp = (e.get('competitions') or [None])[0]
        if not comp:
            continue
        cs = comp.get('competitors') or []
        if len(cs) != 2:
            continue
        by_venue = {c.get('homeAway'): c for c in cs}
        if 'home' not in by_venue or 'away' not in by_venue:
            continue
        h, a = by_venue['home'], by_venue['away']
        tip = dt(e['date'])
        status = e.get('status') or comp.get('status') or {}
        is_final = bool((status.get('type') or {}).get('completed'))
        def score(c):
            try: return int(c['score'])
            except (KeyError, TypeError, ValueError): return None
        games[str(e['id'])] = {
            'game_id': str(e['id']), 'tipoff_utc': iso(tip),
            'home_id': str(h['team']['id']), 'away_id': str(a['team']['id']),
            'home': h['team'].get('displayName') or h['team'].get('name'),
            'away': a['team'].get('displayName') or a['team'].get('name'),
            'home_score': score(h), 'away_score': score(a),
            'is_final': is_final, 'season_type': 2,
            'schedule_url': BASE + '/scoreboard?dates=' + tip.astimezone(ET).strftime('%Y%m%d'),
        }
    return games


def parse_pair(v):
    if v is None: return None
    parts = str(v).replace(' ', '').split('-')
    if len(parts) != 2: return None
    try: return (int(parts[0]), int(parts[1]))
    except ValueError: return None


def numeric(v):
    try: return float(str(v).replace(',', '').strip())
    except (ValueError, TypeError): return None


def stats_dict(items):
    result = {}
    if isinstance(items, dict):
        for k, v in items.items():
            result[k.lower()] = v.get('displayValue', v.get('value', v)) if isinstance(v, dict) else v
    for p in items if isinstance(items, list) else []:
        if not isinstance(p, dict): continue
        v = p.get('displayValue', p.get('value'))
        for k in (p.get('name'), p.get('abbreviation'), p.get('label')):
            if k: result[str(k).lower()] = v
    return result


def pick(d, *keys):
    for k in keys:
        if k.lower() in d and d[k.lower()] is not None:
            return d[k.lower()]
    return None


def parse_team_totals(items):
    d = stats_dict(items)
    pairs = {
        'fg': pick(d, 'fieldGoalsMade-fieldGoalsAttempted', 'fieldGoals', 'FG'),
        'tp': pick(d, 'threePointFieldGoalsMade-threePointFieldGoalsAttempted', 'threePointFieldGoals', '3PT', '3P'),
        'ft': pick(d, 'freeThrowsMade-freeThrowsAttempted', 'freeThrows', 'FT'),
    }
    fg, tp, ft = (parse_pair(pairs[k]) for k in ('fg', 'tp', 'ft'))
    orb = numeric(pick(d, 'offensiveRebounds', 'offRebounds', 'OREB'))
    drb = numeric(pick(d, 'defensiveRebounds', 'defRebounds', 'DREB'))
    tov = numeric(pick(d, 'turnovers', 'totalTurnovers', 'TO'))
    if any(x is None for x in (fg, tp, ft, orb, drb, tov)):
        return None
    made, fga = fg; three, tpa = tp; ftm, fta = ft
    if not (0 < fga <= 150 and 0 <= tpa <= fga and 0 <= three <= tpa and
            0 <= made <= fga and three <= made and 0 <= ftm <= fta <= 90 and
            0 <= orb <= 50 and 0 <= drb <= 80 and 0 <= tov <= 45):
        return None
    return dict(fgm=made, fga=fga, tpm=three, tpa=tpa,
                ftm=ftm, fta=fta, orb=int(orb), drb=int(drb), tov=int(tov))


def player_box_present(box):
    """Require at least five player lines per team, with box-score columns."""
    players = box.get('players') or []
    if len(players) < 2: return False
    for side in players:
        count = 0
        for group in side.get('statistics') or []:
            labels = group.get('labels') or group.get('keys') or []
            if len(labels) < 8: continue
            for athlete in group.get('athletes') or []:
                if len(athlete.get('stats') or []) >= 8:
                    count += 1
        if count < 5: return False
    return True


def parse_boxscore(summary, game, fetched):
    if not player_box_present(summary.get('boxscore') or {}):
        raise ValueError('incomplete individual player box score')
    team_boxes = {}
    for side in summary.get('boxscore', {}).get('teams') or []:
        tid = str((side.get('team') or {}).get('id'))
        values = parse_team_totals(side.get('statistics') or [])
        if values is not None: team_boxes[tid] = values
    if set(team_boxes) != {game['home_id'], game['away_id']}:
        raise ValueError('missing required team box totals for both clubs')
    if not game['is_final'] or game['home_score'] is None or game['away_score'] is None:
        raise ValueError('not verified as completed by scoreboard')
    # Cross-check final score against ESPN independent summary header.
    comps = ((summary.get('header') or {}).get('competitions') or [])
    if not comps: raise ValueError('summary missing competition header')
    head = {str((c.get('team') or {}).get('id')): numeric(c.get('score'))
            for c in comps[0].get('competitors') or []}
    if head.get(game['home_id']) != game['home_score'] or head.get(game['away_id']) != game['away_score']:
        raise ValueError('scoreboard/summary scores disagree')
    # The result is immutable, after comparing both source endpoints.
    return dict(game_id=game['game_id'], home_id=game['home_id'], away_id=game['away_id'],
                home=game['home'], away=game['away'], tipoff_utc=game['tipoff_utc'],
                home_score=game['home_score'], away_score=game['away_score'],
                fetched_at_utc=iso(fetched), source='ESPN scoreboard + summary',
                source_url=BASE + '/summary?event=' + game['game_id'],
                source_sha256=sha_obj(summary), team_stats=team_boxes, verified=True)


def observations(boxes):
    obs = defaultdict(list)
    for b in sorted(boxes.values(), key=lambda v: (v['tipoff_utc'], v['game_id'])):
        h, a = b['home_id'], b['away_id']
        st = b['team_stats']
        for team, opp, home in ((h, a, True), (a, h, False)):
            p, q = st[team], st[opp]
            score = b['home_score'] if home else b['away_score']
            oppscore = b['away_score'] if home else b['home_score']
            poss = (p['fga'] - p['orb'] + p['tov'] + .44*p['fta'] +
                    q['fga'] - q['orb'] + q['tov'] + .44*q['fta']) / 2
            if poss <= 0: raise ValueError('invalid possessions')
            obs[team].append({'id':b['game_id'], 'opponent':opp, 'home':home,
                              'tipoff_utc':b['tipoff_utc'], 'for':p, 'against':q,
                              'points':score, 'opp_points':oppscore,
                              'net100_venue_corrected':100*(score-oppscore)/poss - (1.25 if home else -1.25)})
    return obs


def rate_features(rows, recency=False):
    weights = [2 ** (-((len(rows)-1-i)/10)) if recency else 1.0 for i in range(len(rows))]
    sums = {side: {name:0.0 for name in ('fgm','fga','tpm','tpa','ftm','fta','orb','drb','tov')}
            for side in ('for','against')}
    for w, game in zip(weights, rows):
        for side in ('for','against'):
            for k in sums[side]: sums[side][k] += w * game[side][k]
    p, q = sums['for'], sums['against']
    def divide(n, d):
        if d <= 0: raise ValueError('invalid rate denominator')
        return n / d
    return {
        'off_efg':divide(p['fgm']+.5*p['tpm'],p['fga']),
        'off_tov':divide(p['tov'],p['fga']+.44*p['fta']+p['tov']),
        'off_orb':divide(p['orb'],p['orb']+q['drb']),
        'off_ftr':divide(p['fta'],p['fga']),
        'opp_efg':divide(q['fgm']+.5*q['tpm'],q['fga']),
        'opp_tov':divide(q['tov'],q['fga']+.44*q['fta']+q['tov']),
        'def_reb':divide(p['drb'],p['drb']+q['orb']),
        'opp_ftr':divide(q['fta'],q['fga']),
        'own_3par':divide(p['tpa'],p['fga']),
        'opp_3par_allowed':divide(q['tpa'],q['fga']),
        'fga':p['fga'],
    }


def rank_scores(features):
    teams = sorted(features)
    if len(teams) != 30:
        raise ValueError(f'need 30 teams, found {len(teams)}')
    w_z = {t:0.0 for t in teams}
    for name, weight in FACTORS:
        vals = [features[t][name] for t in teams]
        std = statistics.pstdev(vals)
        if std < 1e-12: raise ValueError('zero leaguewide standard deviation on '+name)
        avg = statistics.mean(vals)
        for t in teams: w_z[t] += weight*(features[t][name]-avg)/std
    total_std = statistics.pstdev(list(w_z.values()))
    if total_std < 1e-12: raise ValueError('degenerate weighted factor distribution')
    return {t: max(0.0,min(10.0,5.0+2*w_z[t]/total_std)) for t in teams}


def adjusted_nets(obs):
    """Fixed 8-game shrinkage; remove +/-1.25 home venue net100 then
    solve adjusted rating = shrink * mean(game net100 + opponent rating), 10 steps.
    Leaguewide recentering enforces zero-sum at each iteration.
    """
    teams = sorted(obs)
    rating = {t:0.0 for t in teams}
    for _ in range(10):
        new = {}
        for t in teams:
            games = obs[t]
            n = len(games)
            raw = statistics.mean(g['net100_venue_corrected']+rating.get(g['opponent'],0)
                                  for g in games)
            new[t] = n/(n+8) * raw
        m = statistics.mean(new.values())
        rating = {t:new[t]-m for t in teams}
    return rating


def sigmoid(v):
    return 1/(1+math.exp(-v))


def compute_probabilities(boxes, home, away):
    obs = observations(boxes)
    if len(obs) != 30: raise ValueError(f'only {len(obs)} distinct NBA teams in pretip archive')
    counts = Counter({t:len(rows) for t,rows in obs.items()})
    if min(counts.values()) < 8:
        raise ValueError('team has fewer than 8 prior completed games')
    if home not in obs or away not in obs: raise ValueError('team missing from archive')
    raw = {t:rate_features(rows) for t,rows in obs.items()}
    rec = {t:rate_features(rows,recency=True) for t,rows in obs.items()}
    raw_scores = rank_scores(raw)
    rec_scores = rank_scores(rec)
    adj = adjusted_nets(obs)
    league_3pa = sum(raw[t]['own_3par']*raw[t]['fga'] for t in raw)/sum(raw[t]['fga'] for t in raw)
    interaction = 1000 * ((raw[home]['own_3par']-league_3pa)*
                          (raw[away]['opp_3par_allowed']-league_3pa)-
                          (raw[away]['own_3par']-league_3pa)*
                          (raw[home]['opp_3par_allowed']-league_3pa))
    edge = (raw_scores[home]-raw_scores[away])/3
    re = (rec_scores[home]-rec_scores[away])/3
    ae = (adj[home]-adj[away])/10
    p = {
      'v2': sigmoid(.07250+.78995*edge),
      'v3_recency': sigmoid(.07451+.30834*edge+.51456*re),
      'v3_shot': sigmoid(.07156+.44626*edge+.63627*ae+.03400*interaction),
    }
    if any(not (0<pv<1) for pv in p.values()): raise ValueError('bad probability')
    inp = {'home_raw':raw_scores[home], 'away_raw':raw_scores[away],
           'home_recency':rec_scores[home], 'away_recency':rec_scores[away],
           'home_adjnet':adj[home], 'away_adjnet':adj[away],
           'shot_interaction':interaction, 'league_3pa':league_3pa,
           'games_per_team':dict(counts), 'total_prior_games':len(boxes)}
    return p, inp


def eligible_timestamp(game, captured):
    tip = dt(game['tipoff_utc'])
    return (tip >= ELIGIBLE_FROM and captured < tip-timedelta(minutes=EARLIEST_LEAD_MIN)
            and captured >= tip-timedelta(hours=FORECAST_WINDOW_H))


def forecast_new(game, historical, captured, save=True):
    if not eligible_timestamp(game,captured): return None
    if dt(game['tipoff_utc']) <= captured: return None
    if game['game_id'] in historical: return None
    pre = {k:v for k,v in historical.items() if dt(v['tipoff_utc']) < dt(game['tipoff_utc'])
           and dt(v['fetched_at_utc']) <= captured}
    if len(pre) != len(historical):
        raise ValueError('historical archive contains game after forecast tipoff')
    probs, inputs = compute_probabilities(pre,game['home_id'],game['away_id'])
    snapshot = [{'game_id':k,'summary_sha256':v['source_sha256']} for k,v in sorted(pre.items())]
    record = {'schema':1, 'model_registry':SOURCE_VERSION,
             'game_id':game['game_id'], 'home_id':game['home_id'], 'away_id':game['away_id'],
             'home':game['home'], 'away':game['away'], 'tipoff_utc':game['tipoff_utc'],
             'captured_at_utc':iso(captured), 'source':'ESPN scoreboard + game-summary boxes',
             'source_scoreboard_url':game['schedule_url'],
             'source_summary_template':BASE+'/summary?event={game_id}',
             'all_prior_boxes_checked':True,
             'max_input_tipoff_utc':max(v['tipoff_utc'] for v in pre.values()),
             'input_box_ids_and_hashes':snapshot,
             'input_snapshot_sha256':sha_obj(snapshot),
             'probability_home':probs, 'inputs':inputs,
             'injury_penalty':0, 'eligible_rule':'regular season + pretip + full league coverage'}
    if save:
        path = ROOT/'forecasts'/f"{game['game_id']}.json"
        if not atomic_new_json(path, record): return None
    return record


def read_json_folder(sub):
    out = {}
    for path in sorted((ROOT/sub).glob('*.json')):
        x = json.loads(path.read_text(encoding='utf8'))
        ident = str(x['game_id'])
        if ident in out: raise ValueError('duplicate game id in '+sub)
        out[ident] = x
    return out


def validated_forecast(f):
    try:
        captured=dt(f['captured_at_utc']); tip=dt(f['tipoff_utc'])
        snapshot=f.get('input_box_ids_and_hashes')
        return (tip>=ELIGIBLE_FROM and captured < tip-timedelta(minutes=EARLIEST_LEAD_MIN)
                and sha_obj(snapshot)==f['input_snapshot_sha256']
                and dt(f['max_input_tipoff_utc'])<tip
                and f['model_registry']==SOURCE_VERSION
                and f['injury_penalty']==0
                and set(f['probability_home'])==set(COEFFICIENTS)
                and all(0<f['probability_home'][m]<1 for m in COEFFICIENTS))
    except (KeyError,ValueError,TypeError): return False


def forecast_commit_evidence(gid, forecast, deadline):
    """Find the unchanged forecast in Git history, before the earlier cutoff."""
    path = ROOT/'forecasts'/f'{gid}.json'
    try:
        def git(*args):
            return subprocess.check_output(['git', *args], cwd=ROOT.parent.parent,
                                           text=True, stderr=subprocess.PIPE, timeout=60).strip()
        rel = path.relative_to(ROOT.parent.parent).as_posix()
        # The private workflow checks out only one commit by default.
        if git('rev-parse', '--is-shallow-repository') == 'true':
            git('fetch', '--unshallow', 'origin', 'main')
        if json.loads(git('show', 'HEAD:'+rel)) != forecast:
            return None
        entries = git('log', '--first-parent', '--diff-filter=A', '--format=%H%x09%cI',
                      'HEAD', '--', rel).splitlines()
        if len(entries) != 1:
            return None
        commit, stamp = entries[0].split('\t')
        if dt(stamp) >= deadline or dt(stamp) < dt(forecast['captured_at_utc']).replace(microsecond=0):
            return None
        if json.loads(git('show', commit+':'+rel)) != forecast:
            return None
        return {'commit':commit, 'committed_at_utc':iso(dt(stamp))}
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return None


def record_outcomes(schedule, warnings=None):
    if warnings is None:
        warnings = []
    forecasts = read_json_folder('forecasts')
    n=0
    for gid,f in forecasts.items():
        if not validated_forecast(f): continue
        game = schedule.get(gid)
        if not game or not game['is_final']: continue
        # A changed timestamp is not a changed fixture; team identity is strict.
        if (str(game['game_id']),game['home_id'],game['away_id']) != (gid,f['home_id'],f['away_id']):
            warnings.append(f'{gid}: quarantined outcome: fixture identity conflict')
            continue
        reconciliation = None
        original, revised = dt(f['tipoff_utc']), dt(game['tipoff_utc'])
        bpath = ROOT/'boxes'/f'{gid}.json'
        if original != revised:
            deadline = min(original,revised)-timedelta(minutes=EARLIEST_LEAD_MIN)
            if (abs(revised-original)>timedelta(minutes=30)
                    or dt(f['captured_at_utc'])>=deadline
                    or dt(f['max_input_tipoff_utc'])>=min(original,revised)):
                warnings.append(f'{gid}: quarantined outcome: unsafe tipoff change {iso(original)} -> {iso(revised)}')
                continue
            if not bpath.exists():
                warnings.append(f'{gid}: quarantined outcome: missing verified box for revised tipoff')
                continue
            box=json.loads(bpath.read_text(encoding='utf8'))
            if (not box.get('verified') or
                    (str(box.get('game_id')),box.get('home_id'),box.get('away_id'),box.get('tipoff_utc')) !=
                    (gid,game['home_id'],game['away_id'],game['tipoff_utc'])):
                warnings.append(f'{gid}: quarantined outcome: revised fixture not confirmed by verified box')
                continue
            # Reuse previously verified evidence only for the same immutable inputs.
            opath = ROOT/'outcomes'/f'{gid}.json'
            prior = json.loads(opath.read_text(encoding='utf8')) if opath.exists() else {}
            audit = prior.get('tipoff_reconciliation') or {}
            evidence = None
            if (prior.get('forecast_sha256')==sha_obj(f) and prior.get('box_sha256')==sha_obj(box)
                    and audit.get('original_tipoff_utc')==iso(original)
                    and audit.get('revised_tipoff_utc')==iso(revised)):
                evidence = audit.get('forecast_commit_evidence')
            if not evidence:
                evidence = forecast_commit_evidence(gid,f,deadline)
            if not evidence:
                warnings.append(f'{gid}: quarantined outcome: pretip Git commit evidence unavailable')
                continue
            reconciliation = {'original_tipoff_utc':iso(original),
                              'revised_tipoff_utc':iso(revised),
                              'forecast_commit_evidence':evidence}
        if not bpath.exists(): continue
        box=json.loads(bpath.read_text(encoding='utf8'))
        if (game['home_score'],game['away_score']) != (box['home_score'],box['away_score']):
            raise ValueError('scores disagree with immutable box: '+gid)
        if game['home_score']==game['away_score']: continue
        obj={'game_id':gid,'home_score':game['home_score'], 'away_score':game['away_score'],
             'home_win':int(game['home_score']>game['away_score']),
             'verified_at_utc':iso(now_utc()), 'source':box['source_url'],
             'forecast_sha256':sha_obj(f), 'box_sha256':sha_obj(box)}
        if reconciliation is not None:
            obj['tipoff_reconciliation']=reconciliation
        if atomic_new_json(ROOT/'outcomes'/f'{gid}.json',obj): n+=1
    return n


def paired_bootstrap_ci(deltas, replicas=2000, seed=20261202):
    """Paired resampling of per-game metric differences; 95% percentile interval.

    No uncertainty interval before n>=20, to avoid pretending that a tiny
    nonrepresentative initial sample gives meaningful bootstrap inference.
    """
    if len(deltas) < 20:
        return None
    rand = random.Random(seed)
    n = len(deltas)
    values = sorted(sum(deltas[rand.randrange(n)] for _ in range(n))/n
                    for _ in range(replicas))
    return [values[int(.025*(replicas-1))], values[int(.975*(replicas-1))]]


def metrics(limit=None):
    forecasts=read_json_folder('forecasts'); outcomes=read_json_folder('outcomes')
    matched=[]
    for gid, out in outcomes.items():
        f=forecasts.get(gid)
        if not f or not validated_forecast(f): continue
        if sha_obj(f)!=out.get('forecast_sha256'): continue
        matched.append((f,out))
    matched.sort(key=lambda pair: (pair[0]['tipoff_utc'],pair[0]['game_id']))
    # Preregistered first 300 distinct eligible scored games, in tipoff order.
    matched=matched[:N_TARGET if limit is None else max(0,min(N_TARGET,int(limit)))]
    by_model={}
    for model in COEFFICIENTS:
        probs=[x['probability_home'][model] for x,_ in matched]
        ys=[v['home_win'] for _,v in matched]
        n=len(probs)
        if not n:
            by_model[model]=None; continue
        errors=[(p-y)**2 for p,y in zip(probs,ys)]
        lls=[-y*math.log(p)-(1-y)*math.log1p(-p) for p,y in zip(probs,ys)]
        bins=[]
        for i in range(10):
            members=[(p,y) for p,y in zip(probs,ys) if min(9,int(10*p))==i]
            bins.append({'bin':f'{i*10}-{(i+1)*10}%', 'n':len(members),
                         'forecast_avg':statistics.mean([p for p,y in members]) if members else None,
                         'actual_home_win_rate':statistics.mean([y for p,y in members]) if members else None})
        by_model[model]={ 'n':n,'correct':sum(int((p>=.5)==bool(y)) for p,y in zip(probs,ys)),
                          'accuracy':sum(int((p>=.5)==bool(y)) for p,y in zip(probs,ys))/n,
                          'brier':statistics.mean(errors),'log_loss':statistics.mean(lls),
                          'calibration_bins':bins}
    paired={}
    for model in ('v3_recency','v3_shot'):
        if by_model.get('v2'):
            by_game = {'brier': [], 'log_loss': [], 'accuracy': []}
            disagree = 0
            for f, out in matched:
                y = out['home_win']
                p0 = f['probability_home']['v2']
                p1 = f['probability_home'][model]
                by_game['brier'].append((p1-y)**2-(p0-y)**2)
                by_game['log_loss'].append((-y*math.log(p1)-(1-y)*math.log1p(-p1))-
                                           (-y*math.log(p0)-(1-y)*math.log1p(-p0)))
                by_game['accuracy'].append(int((p1>=.5)==bool(y))-
                                           int((p0>=.5)==bool(y)))
                disagree += int((p0>=.5)!=(p1>=.5))
            paired[model]={
                'brier_minus_v2':statistics.mean(by_game['brier']),
                'brier_delta_ci95':paired_bootstrap_ci(by_game['brier']),
                'log_loss_minus_v2':statistics.mean(by_game['log_loss']),
                'log_loss_delta_ci95':paired_bootstrap_ci(by_game['log_loss']),
                'accuracy_minus_v2':statistics.mean(by_game['accuracy']),
                'accuracy_delta_ci95':paired_bootstrap_ci(by_game['accuracy']),
                'different_winner_picks':disagree,
            }
    return {'eligible_completed_games':len(matched),'target':N_TARGET,
            'complete':len(matched)==N_TARGET,'models':by_model,'paired':paired,
            'sample_game_ids':[f['game_id'] for f,_ in matched]}


def iter_days(start, stop):
    d=start
    while d<=stop:
        yield d
        d+=timedelta(days=1)


def run():
    moment=now_utc(); ROOT.mkdir(parents=True,exist_ok=True)
    status={'run_at_utc':iso(moment),'status':'starting','warnings':[],
            'new_boxes':0,'new_forecasts':0,'new_outcomes':0,'missing_boxes':[]}
    today_et=moment.astimezone(ET).date()
    # Bootstrap from start of season, then only last five days.
    existing=read_json_folder('boxes')
    bootstrap=not (ROOT/'bootstrap.ok').exists()
    start=SEASON_START if bootstrap else today_et-timedelta(days=5)
    schedule={}
    scoreboard_errors=[]
    for day in iter_days(start,today_et+timedelta(days=2)):
        try:
            raw,url=fetch_json('scoreboard',{'dates':day.strftime('%Y%m%d'),'limit':200})
            schedule.update(parse_schedule(raw))
        except Exception as e: scoreboard_errors.append(f'{day}: {e}')
    if scoreboard_errors:
        status['warnings'].extend(scoreboard_errors)
    # A complete immutable schedule index is necessary to detect missing box scores.
    indexpath=ROOT/'schedule-index.json'
    oldindex=json.loads(indexpath.read_text()) if indexpath.exists() else {}
    for gid,g in schedule.items(): oldindex[gid]=g
    # Promote previously known games that were absent from recent API listings.
    schedule.update(oldindex)
    indexpath.write_text(json.dumps(oldindex,sort_keys=True,indent=2)+'\n')
    for gid,g in sorted(schedule.items(),key=lambda item:item[1]['tipoff_utc']):
        if not g['is_final'] or dt(g['tipoff_utc'])>=moment: continue
        if gid in existing: continue
        try:
            summary,url=fetch_json('summary',{'event':gid})
            box=parse_boxscore(summary,g,now_utc())
            if atomic_new_json(ROOT/'boxes'/f'{gid}.json',box):
                existing[gid]=box; status['new_boxes']+=1
        except Exception as e:
            status['missing_boxes'].append({'game_id':gid,'reason':str(e)[:180]})
    # Re-read immutable boxes rather than rely on in-memory changes.
    existing=read_json_folder('boxes')
    missing_prior=[g['game_id'] for g in schedule.values() if g['is_final']
                   and dt(g['tipoff_utc'])<moment and g['game_id'] not in existing]
    if not scoreboard_errors and not missing_prior:
        (ROOT/'bootstrap.ok').write_text(iso(moment)+'\n')
    else:
        status['warnings'].append(f'global coverage missing {len(missing_prior)} finalized games; forecast blocked')
    # Strict point-in-time and coverage gate. No backfilled predictions.
    known=read_json_folder('forecasts')
    trial_already_complete=metrics()['complete']
    for gid,g in sorted(schedule.items(),key=lambda item:item[1]['tipoff_utc']):
        if trial_already_complete or g['is_final'] or gid in known or not eligible_timestamp(g,moment):continue
        # Guard: missing ANY finalized prior game; otherwise leaguewide scores biased.
        missing_before=[x for x in missing_prior if dt(schedule[x]['tipoff_utc'])<dt(g['tipoff_utc'])]
        if missing_before or scoreboard_errors: continue
        try:
            f=forecast_new(g,existing,now_utc(),save=True)
            if f:
                status['new_forecasts']+=1
                print('FORECAST',f['game_id'],f['home'],'vs',f['away'],f['probability_home'])
        except Exception as e:
            status['warnings'].append(f'{gid} no forecast: {e}')
    status['new_outcomes']=record_outcomes(schedule,status['warnings'])
    status['metrics']=metrics()
    status['status']=('complete' if status['metrics']['complete'] else
                      'ok' if not status['warnings'] else 'blocked_or_partial')
    # Keep the report mutable, but the actual evidence immutable and versioned.
    daystatus=ROOT/'reports'/'latest.json'
    daystatus.parent.mkdir(parents=True,exist_ok=True)
    daystatus.write_text(json.dumps(status,sort_keys=True,indent=2)+'\n')
    m=status['metrics']; n=m['eligible_completed_games']
    lines=[f'# NBA 300-Game Trial — {moment.astimezone(TZ):%Y-%m-%d %H:%M} AST',
           '',f'**Verified scored games: {n}/300.**',
           f"**Operational health:** {status['status']}",
           f"**New this run:** {status['new_forecasts']} forecasts, {status['new_outcomes']} outcomes, {status['new_boxes']} boxes.",
           f"**Unresolved historical game boxes:** {len(missing_prior)}.",
           '', 'Model coefficients unchanged; injury penalty OFF. No retrospective forecasts.']
    if n:
        lines+=['','| Model | Wins | Accuracy | Brier | Log loss |','|---|---:|---:|---:|---:|']
        for model,v in m['models'].items():
            lines.append(f"| {model} | {v['correct']} | {v['accuracy']:.3%} | {v['brier']:.5f} | {v['log_loss']:.5f} |")
    if status['warnings']:
        lines+=['','## Blocking observations']+[f"- {w}" for w in status['warnings'][:20]]
    (ROOT/'reports'/'latest.md').write_text('\n'.join(lines)+'\n')
    for threshold in (50,100,200,300):
        if n >= threshold:
            atomic_new_json(ROOT/'reports'/f'milestone-{threshold}.json',metrics(limit=threshold))
    print(json.dumps({'status':status['status'],'new_forecasts':status['new_forecasts'],
                      'new_outcomes':status['new_outcomes'],'scored':n,
                      'missing':len(missing_prior),'warnings':status['warnings'][:3]},indent=2))
    return 0


if __name__=='__main__':
    try:
        sys.exit(run())
    except Exception as e:
        print('PIPELINE FAILURE:', repr(e),file=sys.stderr)
        raise