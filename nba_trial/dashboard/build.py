"""Build a public, read-only dashboard snapshot from the append-only trial archive."""
from __future__ import annotations
import json
from pathlib import Path
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / 'data'
DEST = Path(__file__).parent / 'data.json'

def read(p):
    try:
        return json.loads(p.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None

def main():
    report = read(DATA / 'reports/latest.json') or {}
    forecasts = []
    for file in sorted((DATA / 'forecasts').glob('*.json')):
        obj = read(file)
        if not obj or not obj.get('all_prior_boxes_checked') or not obj.get('captured_at_utc'):
            continue
        tip = datetime.fromisoformat(obj['tipoff_utc'].replace('Z','+00:00'))
        captured = datetime.fromisoformat(obj['captured_at_utc'].replace('Z','+00:00'))
        if not captured < tip:
            continue
        record = {k:obj.get(k) for k in ('game_id','home','away','tipoff_utc','captured_at_utc','probability_home')}
        outcome = read(DATA / 'outcomes' / (str(obj['game_id']) + '.json'))
        if outcome:
            record['outcome'] = {'winner':outcome.get('winner'), 'home_score':outcome.get('home_score'), 'away_score':outcome.get('away_score')}
        forecasts.append(record)
    blob = {'run_at_utc':report.get('run_at_utc'),
            'published_at_utc':datetime.now(timezone.utc).isoformat(),
            'status':report.get('status','pending'),
            'metrics':report.get('metrics', {'eligible_completed_games':0,'target':300,'models':{}}),
            'count_forecasts':len(forecasts),
            'count_boxes':len(list((DATA/'boxes').glob('*.json'))),
            'missing_boxes':report.get('missing_boxes',[]),
            'warnings':report.get('warnings',[]),
            'games':forecasts}
    DEST.write_text(json.dumps(blob,indent=2,sort_keys=True)+'\n',encoding='utf-8')
    print('Published dashboard snapshot:',len(forecasts),'forecasts')

if __name__=='__main__':
    main()
