"""Every Premier League and Champions League game (not just Liverpool's).

One football-data.org request covers both competitions for the next week
(free plan: PL + UCL, 10 requests/min). It's cached in state/ and refreshed at
most every `refresh_minutes` (default 60), so the 10-minute runs barely add
any load. Liverpool's own games come from liverpool.py (with TV, line-ups,
reminders); here they're skipped so nothing appears twice.
"""
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

from ..format import short_team
from ..keystore import get_secret
from ..models import Event

log = logging.getLogger("notifier")
LFC = 64
CACHE = Path(__file__).resolve().parents[2] / "state" / "football.json"


def fetch(cfg) -> list[Event]:
    if not cfg.get("enabled", True):
        return []
    token = get_secret("FOOTBALL_DATA_TOKEN")
    if not token:
        raise RuntimeError("FOOTBALL_DATA_TOKEN not set")
    now = datetime.now(timezone.utc)
    every = timedelta(minutes=cfg.get("refresh_minutes", 60))
    try:
        saved = json.loads(CACHE.read_text(encoding="utf-8"))
        if now - datetime.fromisoformat(saved["at"]) < every:
            return [Event.from_dict(d) for d in saved["events"]]
    except (FileNotFoundError, ValueError, KeyError):
        pass

    comps = ",".join(cfg.get("competitions", ["PL", "CL"]))
    r = requests.get("https://api.football-data.org/v4/matches",
                     headers={"X-Auth-Token": token}, timeout=20,
                     params={"competitions": comps,
                             "dateFrom": now.date().isoformat(),
                             "dateTo": (now + timedelta(days=cfg.get("days_ahead", 7))).date().isoformat()})
    r.raise_for_status()
    events = []
    for m in r.json().get("matches", []):
        if LFC in (m["homeTeam"].get("id"), m["awayTeam"].get("id")):
            continue                                    # liverpool.py has these
        if m.get("status") in ("CANCELLED",):
            continue
        comp = m.get("competition") or {}
        home = short_team(m["homeTeam"].get("shortName") or m["homeTeam"].get("name") or "TBD")
        away = short_team(m["awayTeam"].get("shortName") or m["awayTeam"].get("name") or "TBD")
        stage = (m.get("stage") or "").replace("_", " ").title()
        events.append(Event(
            id=f"fb-{m['id']}", sport="football", title=f"{home} vs {away}",
            start=datetime.fromisoformat(m["utcDate"].replace("Z", "+00:00")),
            competition=comp.get("name", ""),
            detail=" · ".join(x for x in [
                f"Matchday {m['matchday']}" if m.get("matchday") and stage in ("", "Regular Season", "League Stage") else "",
                stage if stage not in ("", "Regular Season") else ""] if x),
            url="https://www.bbc.co.uk/sport/football/scores-fixtures",
            tags=[f"fdcomp:{comp.get('code', '')}", f"fd:{m['id']}",
                  f"hid:{m['homeTeam'].get('id')}", f"aid:{m['awayTeam'].get('id')}"]
                 + ([f"md:{m['matchday']}"] if m.get("matchday") else [])
                 + (["postponed"] if m.get("status") in ("POSTPONED", "SUSPENDED") else []),
        ))
    log.info("Football: %d PL/UCL games in the next week", len(events))
    try:
        CACHE.parent.mkdir(exist_ok=True)
        CACHE.write_text(json.dumps({"at": now.isoformat(), "events": [e.to_dict() for e in events]}),
                         encoding="utf-8")
    except OSError:
        pass
    return events
