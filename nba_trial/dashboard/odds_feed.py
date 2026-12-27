"""Optional sportsbook-price adapter for the public NBA model dashboard.

Data is sourced from The Odds API v4, NOT Yahoo Sports. Keys are never written
to public files or the browser. Quota-aware, immutable forecasting unaffected.
Moneyline quotes are observations, not proof of value or eligible predictions.
"""
from __future__ import annotations

from datetime import datetime, timezone, timedelta
from pathlib import Path
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request

HERE = Path(__file__).resolve().parent
PREDICTIONS = HERE / "data.json"
DEST = HERE / "odds.json"
EVIDENCE_DIR = HERE.parent / "data" / "odds" / "snapshots"
ODDS_URL = "https://api.the-odds-api.com/v4/sports/basketball_nba/odds"
ALLOWED_HOURS_UTC = {0, 1, 2, 3, 12, 20, 21, 22, 23}
POLL_INTERVAL = timedelta(minutes=56)
MAX_GAME_DELTA = timedelta(hours=3)
MAX_EVENT_HORIZON = timedelta(hours=36)
MAX_QUOTE_AGE = timedelta(minutes=30)


def utc(t=None):
    return t.astimezone(timezone.utc) if t is not None else datetime.now(timezone.utc)


def parse_time(value):
    try:
        result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return result.astimezone(timezone.utc) if result.tzinfo else None
    except (TypeError, ValueError, OverflowError):
        return None


def iso(t):
    return utc(t).isoformat(timespec="seconds").replace("+00:00", "Z")


def read(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_if_changed(value, path=None):
    path = DEST if path is None else path
    rendered = json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    if path.exists() and path.read_text(encoding="utf-8") == rendered:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(rendered, encoding="utf-8")
    return True


def normalized_team(value):
    text = re.sub(r"[^a-z0-9]", "", str(value).lower())
    return {
        "laclippers": "losangelesclippers",
        "lakers": "losangeleslakers",
        "sixers": "philadelphia76ers",
        "nyknicks": "newyorkknicks",
        "goldenstate": "goldenstatewarriors",
    }.get(text, text)


def reference_games(data, now):
    games = data.get("games", [])
    chosen = []
    for game in games if isinstance(games, list) else []:
        if not isinstance(game, dict):
            continue
        tip = parse_time(game.get("tipoff_utc"))
        if not tip or not now < tip <= now + MAX_EVENT_HORIZON:
            continue
        if not game.get("game_id") or not game.get("home") or not game.get("away"):
            continue
        chosen.append(game)
    return chosen


def parse_events(events, forecast_games, now):
    """Match both teams and scheduled start; reject ambiguous multi-match cases."""
    accepted = []
    if not isinstance(events, list):
        raise ValueError("Unexpected odds API response type")
    for forecast in forecast_games:
        tip = parse_time(forecast["tipoff_utc"])
        if not tip or now >= tip:
            continue
        candidates = []
        home_key = normalized_team(forecast["home"])
        away_key = normalized_team(forecast["away"])
        for event in events:
            if not isinstance(event, dict):
                continue
            commence = parse_time(event.get("commence_time"))
            if (not commence or abs(commence - tip) > MAX_GAME_DELTA
                or not now < commence):
                continue
            if normalized_team(event.get("home_team")) != home_key or normalized_team(event.get("away_team")) != away_key:
                continue
            candidates.append(event)
        if len(candidates) != 1:
            continue
        event = candidates[0]
        providers = []
        seen_keys = set()
        for bookmaker in event.get("bookmakers", []):
            if not isinstance(bookmaker, dict):
                continue
            for market in bookmaker.get("markets", []):
                if not isinstance(market, dict) or market.get("key") != "h2h":
                    continue
                # Market timestamp is the provider\'s observation of the bookmaker quote.
                # Do not substitute a bookmaker-wide timestamp for this specific market.
                updated = parse_time(market.get("last_update"))
                key_id = str(bookmaker.get("key") or "").strip().lower()
                if (not key_id or not bookmaker.get("title") or key_id in seen_keys
                    or not updated or updated > now or now - updated > MAX_QUOTE_AGE
                    or updated >= tip or updated >= commence):
                    continue
                outcomes = market.get("outcomes", [])
                found = {}
                for entry in outcomes if isinstance(outcomes, list) else []:
                    if not isinstance(entry, dict):
                        continue
                    key = normalized_team(entry.get("name"))
                    if key not in (home_key, away_key) or key in found:
                        continue
                    val = entry.get("price")
                    # Request oddsFormat=american. Exclude invalid or unusable values.
                    if isinstance(val, bool) or not isinstance(val, (int, float)) or abs(val) < 100:
                        continue
                    found[key] = int(val)
                if set(found) != {home_key, away_key}:
                    continue
                seen_keys.add(key_id)
                providers.append({
                    "bookmaker": str(bookmaker.get("title") or bookmaker.get("key") or "Unknown")[:90],
                    "bookmaker_key": key_id[:64],
                    "market_updated_at_utc": iso(updated),
                    "home_american": found[home_key],
                    "away_american": found[away_key],
                })
        providers.sort(key=lambda x: (x["bookmaker_key"], x["market_updated_at_utc"]))
        if providers:
            accepted.append({
                "game_id": str(forecast["game_id"]),
                "home": forecast["home"],
                "away": forecast["away"],
                "tipoff_utc": forecast["tipoff_utc"],
                "odds_event_id": str(event.get("id") or "")[:80],
                "provider_commence_at_utc": iso(parse_time(event["commence_time"])),
                "bookmakers": providers,
            })
    return accepted


def archive_snapshot(snapshot, captured):
    """Persist each successful pretip poll independently of the rotating dashboard."""
    if snapshot.get("status") != "ok" or not snapshot.get("games"):
        return False
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    path = EVIDENCE_DIR / (captured.strftime("%Y%m%dT%H%M%S%fZ") + ".json")
    rendered = json.dumps(snapshot, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    try:
        with path.open("x", encoding="utf-8") as handle:
            handle.write(rendered)
    except FileExistsError:
        if path.read_text(encoding="utf-8") != rendered:
            raise ValueError("Conflicting odds snapshot; existing evidence preserved")
        return False
    return True


def refresh_evidence_index():
    """Small discovery index; individual snapshot files remain write-once."""
    paths = sorted(p.name for p in EVIDENCE_DIR.glob("[0-9]*.json") if p.is_file())
    write_if_changed({"snapshot_count": len(paths), "snapshots": paths}, EVIDENCE_DIR / "index.json")


def publish(now=None, key=None, force=False, opener=None):
    fixed_clock = now is not None
    now = utc(now)
    key = (os.environ.get("THE_ODDS_API_KEY", "") if key is None else key).strip()
    current = read(DEST)
    if not key:
        if current.get("status") != "not_configured":
            write_if_changed({
                "status": "not_configured",
                "source": "The Odds API (not Yahoo)",
                "message": "Optional sportsbook feed awaits THE_ODDS_API_KEY GitHub Actions secret.",
                "games": []
            })
        return {"status": "not_configured", "games": 0}
    # Limit free plan usage. Even a manual run must not burn needless requests.
    last = parse_time(current.get("queried_at_utc"))
    if not force and last and now - last < POLL_INTERVAL:
        return {"status": "cached", "games": len(current.get("games", []))}
    if not force and now.hour not in ALLOWED_HOURS_UTC:
        return {"status": "off_hours", "games": len(current.get("games", []))}
    games = reference_games(read(PREDICTIONS), now)
    if not games:
        return {"status": "no_upcoming_forecasts", "games": 0}
    params = urllib.parse.urlencode({
        "apiKey": key, "regions": os.environ.get("ODDS_REGION", "us"),
        "markets": "h2h", "oddsFormat": "american",
        "dateFormat": "iso",
    })
    request = urllib.request.Request(ODDS_URL + "?" + params,
                                      headers={"User-Agent": "NBA300Prospective/1.0", "Accept": "application/json"})
    opener = opener or urllib.request.urlopen
    base = {
        "source": "The Odds API (not Yahoo)",
        "source_url": "https://the-odds-api.com/sports/nba-odds.html",
        "queried_at_utc": iso(now), "timestamp_definition": "provider observed bookmaker market last_update",
        "provider_endpoint": ODDS_URL, "region": os.environ.get("ODDS_REGION", "us"),
        "odds_format": "american", "market": "h2h",
        "status": "unavailable", "games": [],
    }
    try:
        with opener(request, timeout=20) as response:
            events = json.loads(response.read().decode("utf-8"))
            captured = now if fixed_clock else utc()
            base["retrieved_at_utc"] = iso(captured)
            base["games"] = parse_events(events, games, captured)
            base["status"] = "ok" if base["games"] else "no_matching_live_prices"
            remaining = response.headers.get("x-requests-remaining")
            if remaining is not None and str(remaining).isdigit():
                base["quota_remaining"] = int(remaining)
    except urllib.error.HTTPError as error:
        base["status"] = "provider_http_error"
        base["error_http_status"] = int(error.code)
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, ValueError):
        base["status"] = "provider_unavailable"
    # Keep timestamped evidence separate from the rotating latest view and frozen forecasts.
    # Only the public endpoint (without authentication parameters) is persisted.
    if base["status"] == "ok":
        try:
            archive_snapshot(base, captured)
            refresh_evidence_index()
        except (OSError, ValueError):
            # An odds archive error must not prevent model records from being published.
            base["status"] = "archive_error"
            base["games"] = []
    write_if_changed(base)
    return {"status": base["status"], "games": len(base["games"])}


if __name__ == "__main__":
    print(json.dumps(publish(), sort_keys=True))
