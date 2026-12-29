"""Independent V4 paper-trial ledger: no changes to frozen model logic."""
from __future__ import annotations
from datetime import datetime, timedelta, timezone
from pathlib import Path
from functools import lru_cache
import json, math, random, re, statistics, subprocess
from collections import defaultdict
from nba_trial import pipeline as p

REPO = Path(__file__).resolve().parents[2]
DATA = REPO / "nba_trial/data"
PROTOCOL = REPO / "nba_trial/research/v4_protocol.json"
LEDGER = DATA / "v4_disagreement" / "decisions"
REPORT = DATA / "v4_disagreement" / "latest.json"
SNAPS = DATA / "odds/snapshots"
SOURCE = "ESPN public game odds"
CLASS = "source_observed_pretip_only"
BOOK = "espn:100"
TZ = timezone(timedelta(hours=-4))

def read(path):
    try:
        return json.loads(path.read_text(encoding="utf8"))
    except (OSError,ValueError):
        return None

def stamp(value):
    try:
        x=datetime.fromisoformat(str(value).replace("Z","+00:00"))
        return x.astimezone(timezone.utc) if x.tzinfo else None
    except (ValueError,TypeError):
        return None

def iso(value):
    return value.astimezone(timezone.utc).isoformat().replace("+00:00","Z")

def git(*args):
    return subprocess.check_output(["git",*args],cwd=REPO,stderr=subprocess.PIPE,timeout=30)

@lru_cache(maxsize=None)
def evidence(path):
    """Require byte-identical current and introduction-commit files on main history."""
    try:
        rel=path.relative_to(REPO).as_posix()
        raw=path.read_bytes()
        if git("show","HEAD:"+rel)!=raw:
            return None
        rows=git("log","--first-parent","--diff-filter=A","--format=%H%x09%cI","HEAD","--",rel).decode().splitlines()
        if len(rows)!=1:
            return None
        sha,when=rows[0].split("\t")
        if not stamp(when) or git("show",sha+":"+rel)!=raw:
            return None
        return {"commit":sha,"committed_at_utc":iso(stamp(when))}
    except (OSError,ValueError,subprocess.SubprocessError):
        return None

def valid_id(gid):
    return isinstance(gid,str) and re.fullmatch(r"[0-9]{1,15}",gid) is not None

def finite(x):
    return isinstance(x,(int,float)) and not isinstance(x,bool) and math.isfinite(x)

def dec(x):
    if not finite(x) or abs(x)<100 or abs(x)>100000 or int(x)!=x:
        return None
    return 1+x/100 if x>0 else 1+100/-x

def valid_quote(snap, game, f, protocol, activation, decision_time, source_ev):
    """Explicit identity, whole market, source class and point-in-time gates."""
    if snap.get("source")!=SOURCE or snap.get("evidence_class")!=CLASS or snap.get("status")!="ok":
        return None
    if any(game.get(k)!=f.get(k) for k in ("game_id","home","away","tipoff_utc")):
        return None
    gid=f.get("game_id")
    if (not valid_id(gid) or game.get("source_url")!=f"https://sports.core.api.espn.com/v2/sports/basketball/leagues/nba/events/{gid}/competitions/{gid}/odds"
        or not re.fullmatch(r"[0-9a-f]{64}",str(game.get("response_sha256","")))):
        return None
    tip,obs,cmt,cap=map(stamp,(f.get("tipoff_utc"),game.get("retrieved_at_utc"),
        source_ev.get("committed_at_utc"),f.get("captured_at_utc")))
    if not all((tip,obs,cmt,cap)):
        return None
    # Commit timestamp resolution is one second; permit subsecond source times within that second.
    if not (activation<=obs<=decision_time<tip-timedelta(minutes=protocol["minimum_decision_lead_minutes"])
            and cap<=obs and obs.replace(microsecond=0)<=cmt<=decision_time
            and decision_time-obs<=timedelta(minutes=protocol["maximum_observation_age_minutes"])):
        return None
    if cmt>=tip:
        return None
    quotes=[q for q in game.get("bookmakers",[]) if q.get("bookmaker_key")==BOOK and q.get("bookmaker")=="DraftKings"]
    if len(quotes)!=1:
        return None
    q=quotes[0]
    if (q.get("evidence_class")!=CLASS or q.get("retrieved_at_utc")!=game.get("retrieved_at_utc")
        or q.get("market_updated_at_utc") is not None):
        return None
    if not all(dec(q.get(k)) is not None for k in ("home_american","away_american","home_spread_american","away_spread_american")):
        return None
    hs,as_=q.get("home_spread"),q.get("away_spread")
    if not finite(hs) or not finite(as_) or abs(hs+as_)>1e-8 or abs(hs)>100:
        return None
    return q

def decision_core(f,q,protocol):
    prob=f["probability_home"]["v3_recency"]
    if not finite(prob) or not 0<prob<1:
        raise ValueError("invalid probability")
    margin=protocol["margin_coefficient"]*math.log(prob/(1-prob))
    edge=margin+q["home_spread"]
    side="home" if edge>0 else "away" if edge<0 else None
    line=q[side+"_spread"] if side else None
    price=q[side+"_spread_american"] if side else None
    eligible=bool(side and abs(edge)>=protocol["minimum_disagreement_points"] and dec(price)>=protocol["minimum_decimal_price"])
    reason=("below disagreement threshold" if abs(edge)<protocol["minimum_disagreement_points"] else
            "below minimum observed price" if not eligible else
            "positive handicap" if line>0 else "negative handicap shadow" if line<0 else "zero handicap shadow")
    market_p=(1/dec(q["home_american"]))/(1/dec(q["home_american"])+1/dec(q["away_american"]))
    return {"model_home_probability":prob,"market_home_no_vig_probability":market_p,
            "model_home_margin":margin,"market_home_margin":-q["home_spread"],
            "home_margin_disagreement":edge,"side":side,"handicap":line,"price_american":price,
            "primary":bool(eligible and line>0),"negative_shadow":bool(eligible and line<0),
            "reason":reason,"quote":q}

def candidate(snap_path,game,f,protocol,activation,now):
    sev=evidence(snap_path)
    fp=DATA/"forecasts"/(f["game_id"]+".json")
    fev=evidence(fp)
    if not sev or not fev or not p.validated_forecast(f):
        return None
    snap=read(snap_path)
    q=valid_quote(snap,game,f,protocol,activation,now,sev) if snap else None
    fc=stamp(fev["committed_at_utc"])
    if q is None or not fc or not stamp(f["captured_at_utc"]).replace(microsecond=0)<=fc<=now:
        return None
    return {"game_id":f["game_id"],"home":f["home"],"away":f["away"],"tipoff_utc":f["tipoff_utc"],
            "decided_at_utc":iso(now),"protocol_id":protocol["id"],"protocol_sha256":p.sha_obj(protocol),
            "forecast_sha256":p.sha_obj(f),"forecast_evidence":fev,
            "snapshot_file":snap_path.name,"snapshot_sha256":p.sha_obj(snap),
            "snapshot_evidence":sev,"observed_at_utc":game["retrieved_at_utc"],
            **decision_core(f,q,protocol)}

def verify_decision(path,protocol,activation):
    r=read(path)
    if not r or not valid_id(r.get("game_id")) or r.get("protocol_sha256")!=p.sha_obj(protocol):
        return None
    tip,when=stamp(r.get("tipoff_utc")),stamp(r.get("decided_at_utc"))
    ev=evidence(path)
    committed=stamp(ev["committed_at_utc"]) if ev else None
    if not tip or not when or not committed or not activation<=when<tip or not when.replace(microsecond=0)<=committed<tip:
        return None
    n=r.get("snapshot_file","")
    if not re.fullmatch(r"[0-9]{8}T[0-9]{12}Z\.json",n):
        return None
    sp=SNAPS/n
    snap=read(sp)
    f=read(DATA/"forecasts"/(r["game_id"]+".json"))
    if not snap or not f:
        return None
    games=[g for g in snap.get("games",[]) if g.get("game_id")==r["game_id"]]
    if len(games)!=1:
        return None
    verified=candidate(sp,games[0],f,protocol,activation,when)
    return r if verified==r else None

def gain(margin, price):
    if margin>0: return dec(price)-1
    if margin<0: return -1.0
    return 0.0

def settle(r, score):
    q=r["quote"]
    diff=score["home_score"]-score["away_score"]
    side=r["side"]; h=side=="home"
    model_home=r["model_home_probability"]>=.5
    book_home=r["market_home_no_vig_probability"]>=.5
    val=lambda flag: diff if flag else -diff
    ml=lambda flag: gain(val(flag),q[("home" if flag else "away")+"_american"])
    return {"game_id":r["game_id"],"tipoff_utc":r["tipoff_utc"],"slate":stamp(r["tipoff_utc"]).astimezone(TZ).date().isoformat(),
            "primary":r["primary"],"negative_shadow":r["negative_shadow"],"actual_home_margin":diff,
            "spread_return":gain(val(h)+r["handicap"],r["price_american"]) if side else None,
            "same_team_moneyline_return":ml(h) if side else None,
            "model_winner_moneyline_return":ml(model_home),"market_favorite_moneyline_return":ml(book_home),
            "model_brier":(r["model_home_probability"]-int(diff>0))**2,
            "market_brier":(r["market_home_no_vig_probability"]-int(diff>0))**2,
            "model_margin_abs_error":abs(diff-r["model_home_margin"]),
            "market_margin_abs_error":abs(diff-r["market_home_margin"]),
            "model_correct":int(model_home==(diff>0)),"market_correct":int(book_home==(diff>0))}

def cluster_ci(rows,key,baseline=None):
    groups=defaultdict(list)
    for r in rows:
        groups[r["slate"]].append(r[key]-(r[baseline] if baseline else 0))
    if len(rows)<20 or len(groups)<10:
        return None
    sets=list(groups.values()); rng=random.Random(20261229)
    means=[]
    for _ in range(2000):
        sample=[x for _ in range(len(sets)) for x in sets[rng.randrange(len(sets))]]
        means.append(statistics.mean(sample))
    means.sort()
    return [means[49],means[1949]]

def returns(rows,key):
    v=[r[key] for r in rows]
    w=sum(x>0 for x in v);l=sum(x<0 for x in v);z=len(v)-w-l
    return {"settled":len(v),"wins":w,"losses":l,"pushes":z,"hit_rate_ex_push":w/(w+l) if w+l else None,
            "paper_units":sum(v),"paper_roi":statistics.mean(v) if v else None,
            "roi_cluster_ci95":cluster_ci(rows,key)}

def group(rows):
    keys=("spread_return","same_team_moneyline_return","model_winner_moneyline_return","market_favorite_moneyline_return")
    return {"settled":len(rows),"slates":len({r["slate"] for r in rows}),
            "strategies":{key:returns(rows,key) for key in keys},
            "spread_minus_model_ml_paired_roi_ci95":cluster_ci(rows,"spread_return","model_winner_moneyline_return")}

def write_report(obj):
    REPORT.parent.mkdir(parents=True,exist_ok=True)
    REPORT.write_text(json.dumps(obj,indent=2,sort_keys=True)+"\n",encoding="utf8")

def run():
    protocol=read(PROTOCOL)
    pe=evidence(PROTOCOL)
    if not protocol or not pe:
        write_report({"status":"blocked_protocol_not_committed"})
        return
    activation=stamp(pe["committed_at_utc"])
    now=datetime.now(timezone.utc)
    dashboard=read(DATA.parent/"dashboard/data.json") or {}
    sample=set(dashboard.get("metrics",{}).get("sample_game_ids",[]))
    schedule=read(DATA/"schedule-index.json") or {}
    snapshot_index=read(SNAPS/"index.json") or {}
    existing=list(LEDGER.glob("*.json"))
    records=[]; invalid=[]; settled=[]; pending=[]
    for path in existing:
        r=verify_decision(path,protocol,activation)
        if not r:
            invalid.append(path.stem);continue
        records.append(r)
        out=read(DATA/"outcomes"/(r["game_id"]+".json"))
        if out and out.get("forecast_sha256")==r["forecast_sha256"] and r["game_id"] in sample:
            if all(finite(out.get(key)) for key in ("home_score","away_score")) and out["home_score"]!=out["away_score"]:
                settled.append(settle(r,out));continue
        if now<stamp(r["tipoff_utc"]):
            pending.append(r)
    settled.sort(key=lambda r:(r["tipoff_utc"],r["game_id"]))
    primary=[r for r in settled if r["primary"]][:protocol["primary_target_settled"]]
    negative=[r for r in settled if r["negative_shadow"]]
    new=[]
    if len(primary)<protocol["primary_target_settled"] and not dashboard.get("metrics",{}).get("complete"):
        for name in sorted(snapshot_index.get("snapshots",[])):
            if not isinstance(name,str) or not re.fullmatch(r"[0-9]{8}T[0-9]{12}Z\.json",name):
                continue
            sp=SNAPS/name
            snap=read(sp)
            if not snap: continue
            obs=stamp(snap.get("retrieved_at_utc"))
            if not obs or obs<activation or obs>now or now-obs>timedelta(minutes=protocol["maximum_observation_age_minutes"]):
                continue
            for game in snap.get("games",[]):
                gid=game.get("game_id")
                if not valid_id(gid) or (LEDGER/(gid+".json")).exists():
                    continue
                f=read(DATA/"forecasts"/(gid+".json"))
                s=schedule.get(gid,{})
                if not f or s.get("is_final") is not False or any(s.get(k)!=f.get(k) for k in ("home_id","away_id","tipoff_utc","game_id")):
                    continue
                moment=datetime.now(timezone.utc)
                if moment>=stamp(f["tipoff_utc"])-timedelta(minutes=protocol["minimum_decision_lead_minutes"]):
                    continue
                r=candidate(sp,game,f,protocol,activation,moment)
                if r and p.atomic_new_json(LEDGER/(gid+".json"),r):
                    new.append(r)
    def avg(key):
        return statistics.mean(r[key] for r in settled) if settled else None
    status="complete" if len(primary)>=protocol["primary_target_settled"] else "active" if not dashboard.get("metrics",{}).get("complete") else "original_trial_complete"
    obj={"status":status,"protocol_id":protocol["id"],"protocol_commit":pe,"activated_at_utc":iso(activation),
         "run_at_utc":iso(now),"evidence_class":CLASS,"target_primary_settled":protocol["primary_target_settled"],
         "verified_locked_decisions":len(records),"verified_settled_games":len(settled),
         "invalid_or_uncommitted_decisions":invalid,"new_decisions_awaiting_commit":new,
         "verified_upcoming_decisions":pending,"primary":group(primary),"negative_shadow":group(negative),
         "checkpoints":{str(n):group(primary[:n]) for n in protocol["checkpoints"] if len(primary)>=n},
         "all_locked_games_comparison":{k:avg(k) for k in ("model_brier","market_brier","model_margin_abs_error","market_margin_abs_error","model_correct","market_correct")},
         "settled_records":settled,"note":"Hypothetical source-observed paper results. No bookmaker publication timestamp; not executable prices or strict consensus."}
    write_report(obj)
    print(json.dumps({"status":status,"new_decisions":len(new),"validated":len(records),"primary_settled":len(primary),"shadow_settled":len(negative)}))

if __name__=="__main__":
    run()
