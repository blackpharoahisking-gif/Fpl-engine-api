"""Keyless observations of the public ESPN NBA odds feed.

A retrieval timestamp is NOT a bookmaker publication timestamp. These are
prospective source observations, separate from the strict consensus benchmark.
"""
from __future__ import annotations
from datetime import timedelta
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import math
import re
import urllib.error
import urllib.request

from nba_trial.dashboard import odds_feed as base

ROOT = Path(__file__).resolve().parents[1]
SCHEDULE = ROOT / "data" / "schedule-index.json"
FORECASTS = ROOT / "data" / "forecasts"
SOURCE = "ESPN public game odds"
EVIDENCE = "source_observed_pretip_only"
CORE = "https://sports.core.api.espn.com/v2/sports/basketball/leagues/nba/events"
INTERVAL = timedelta(minutes=55)
HORIZON = timedelta(hours=24)
MIN_LEAD = timedelta(minutes=5)
MAX_GAMES = 16

def valid_id(value):
    return re.fullmatch(r"[0-9]{1,15}", str(value or "")) is not None

def endpoint(gid):
    if not valid_id(gid):
        raise ValueError("invalid event ID")
    return f"{CORE}/{gid}/competitions/{gid}/odds"

def american(value):
    try:
        x = float(value)
        return int(x) if math.isfinite(x) and x.is_integer() and 100 <= abs(x) <= 100000 else None
    except (ValueError, TypeError, OverflowError):
        return None

def number(value):
    try:
        x = float(value)
        return x if math.isfinite(x) else None
    except (ValueError, TypeError, OverflowError):
        return None

def field(obj, *keys):
    for k in keys:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(k)
    return obj

def team_id(odds):
    ref = field(odds, "team", "$ref")
    if not isinstance(ref, str):
        return None
    match = re.search(r"/teams/([0-9]+)(?:[/?]|$)", ref)
    return match.group(1) if match else None

def eligible_games(dashboard, schedule, now):
    selected = []
    for g in base.reference_games(dashboard, now):
        gid = str(g["game_id"])
        if not valid_id(gid) or g.get("outcome"):
            continue
        f = base.read(FORECASTS / (gid + ".json"))
        s = schedule.get(gid, {})
        if (not f or not s or s.get("is_final") is not False
            or str(f.get("game_id")) != gid or str(s.get("game_id")) != gid):
            continue
        if any(str(f.get(key)) != str(s.get(key)) for key in ("home_id", "away_id", "home", "away")):
            continue
        if any(f.get(key) != g.get(key) for key in ("home", "away", "tipoff_utc")):
            continue
        if not all(valid_id(f.get(k)) for k in ("home_id","away_id")):
            continue
        ft, st = base.parse_time(f.get("tipoff_utc")), base.parse_time(s.get("tipoff_utc"))
        if not ft or not st or ft != st or not now + MIN_LEAD < ft <= now + HORIZON:
            continue
        selected.append(dict(g, home_id=str(f["home_id"]), away_id=str(f["away_id"])))
    return sorted(selected, key=lambda g:g["tipoff_utc"])[:MAX_GAMES]

def parse_game(payload, game, retrieved, source_url, response_hash):
    tip = base.parse_time(game.get("tipoff_utc"))
    if tip is None or retrieved + MIN_LEAD >= tip or not isinstance(payload, dict):
        return None
    items = payload.get("items")
    if not isinstance(items, list):
        return None
    providers = []
    seen = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        name = field(item, "provider", "name")
        key = field(item, "provider", "id")
        if not isinstance(name, str) or not name.strip() or not valid_id(key) or str(key) in seen:
            continue
        # Match the resource to the game and the exact home/away team IDs.
        ref = item.get("$ref", "")
        gid = str(game["game_id"])
        if not isinstance(ref,str) or f"/events/{gid}/competitions/{gid}/odds/" not in ref:
            continue
        h,a=item.get("homeTeamOdds"),item.get("awayTeamOdds")
        if team_id(h) != game["home_id"] or team_id(a) != game["away_id"]:
            continue
        hc,ac=field(h,"current"),field(a,"current")
        curr=item.get("current")
        # Use only explicitly identified current fields; never copy opening/closing values.
        hm,am=american(field(hc,"moneyLine","american")),american(field(ac,"moneyLine","american"))
        hs,ass=number(field(hc,"pointSpread","american")),number(field(ac,"pointSpread","american"))
        hp,ap=american(field(hc,"spread","american")),american(field(ac,"spread","american"))
        total=number(field(curr,"total","american"))
        over,under=american(field(curr,"over","american")),american(field(curr,"under","american"))
        quote={"bookmaker":name.strip()[:90],"bookmaker_key":"espn:"+str(key),
               "retrieved_at_utc":base.iso(retrieved),"market_updated_at_utc":None,
               "timestamp_definition":"observed on ESPN, bookmaker update time unavailable",
               "evidence_class":EVIDENCE}
        if hm is not None and am is not None:
            quote.update(home_american=hm,away_american=am)
        if (hs is not None and ass is not None and abs(hs+ass)<1e-8 and abs(hs)<=100
            and hp is not None and ap is not None):
            quote.update(home_spread=hs,away_spread=ass,home_spread_american=hp,away_spread_american=ap)
        if total is not None and 0<total<500 and over is not None and under is not None:
            quote.update(total=total,over_american=over,under_american=under)
        if not any(k in quote for k in ("home_american","home_spread","total")):
            continue
        seen.add(str(key))
        providers.append(quote)
    if not providers:
        return None
    return {"game_id":str(game["game_id"]),"home":game["home"],"away":game["away"],
            "tipoff_utc":game["tipoff_utc"],"source_url":source_url,
            "response_sha256":response_hash,"retrieved_at_utc":base.iso(retrieved),
            "bookmakers":providers}

def fetch(url):
    req=urllib.request.Request(url,headers={"Accept":"application/json","User-Agent":"NBA300Prospective/1.0"})
    with urllib.request.urlopen(req,timeout=8) as response:
        return response.read(2_000_000)

def publish(now=None, fetcher=None, force=False):
    fixed=now is not None
    now=base.utc(now)
    fetcher=fetcher or fetch
    prev=base.read(base.DEST)
    last=base.parse_time(prev.get("queried_at_utc"))
    if not force and prev.get("source")==SOURCE and last and now-last<INTERVAL:
        return {"status":"cached","games":len(prev.get("games",[]))}
    games=eligible_games(base.read(base.PREDICTIONS),base.read(SCHEDULE),now)
    output={"status":"no_upcoming_forecasts","source":SOURCE,"evidence_class":EVIDENCE,
            "source_url":"https://www.espn.com/nba/scoreboard",
            "queried_at_utc":base.iso(now),"timestamp_definition":"source retrieval only, not originating bookmaker update",
            "markets":["h2h","spreads","totals"],"games":[],"requested_games":len(games),"failed_games":[]}
    def one(g):
        try:
            url=endpoint(g["game_id"])
            raw=fetcher(url)
            retrieved=now if fixed else base.utc()
            parsed=parse_game(json.loads(raw),g,retrieved,url,hashlib.sha256(raw).hexdigest())
            return (g["game_id"],parsed)
        except (OSError, ValueError, TypeError, urllib.error.URLError, TimeoutError):
            return (g["game_id"],None)
    if games:
        with ThreadPoolExecutor(max_workers=3) as pool:
            for gid,record in pool.map(one,games):
                if record: output["games"].append(record)
                else: output["failed_games"].append(gid)
        output["status"]="ok" if output["games"] else "no_matching_live_prices"
        captured=now if fixed else base.utc()
        output["retrieved_at_utc"]=base.iso(captured)
        if output["games"]:
            try:
                base.archive_snapshot(output,captured)
                base.refresh_evidence_index()
            except (OSError,ValueError):
                output["status"]="archive_error"
                output["games"]=[]
    base.write_if_changed(output)
    return {"status":output["status"],"games":len(output["games"]),"failed":len(output["failed_games"])}

if __name__=="__main__":
    print(json.dumps(publish(),sort_keys=True))
