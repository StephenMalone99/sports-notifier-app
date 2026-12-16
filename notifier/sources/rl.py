"""Rocket League: RLCS Majors and the World Championship, from PandaScore.

Same API key and free plan as CS2 (PandaScore keeps Rocket League under /rl/).
Each event (a PandaScore "serie") becomes one entry, plus its matches from the
playoffs onward, so the morning summary can list today's games and you get a
ping before the grand final.
"""
import logging
from datetime import datetime, timedelta, timezone

import requests

from ..format import short_team
from ..keystore import get_secret
from ..models import Event

BASE = "https://api.pandascore.co/rl"
log = logging.getLogger("notifier")


def _dt(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


def _get(headers, path, params):
    r = requests.get(f"{BASE}/{path}", headers=headers, timeout=20,
                     params={**params, "per_page": 100, "sort": "begin_at"})
    r.raise_for_status()
    return r.json()


def fetch(cfg) -> list[Event]:
    if not cfg.get("enabled", True):
        return []
    token = get_secret("PANDASCORE_TOKEN")
    if not token:
        raise RuntimeError("PANDASCORE_TOKEN not set")
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    tiers = {t.lower() for t in cfg.get("tiers", ["s"])}
    include = [k.lower() for k in cfg.get("always_include", ["major", "world championship"])]
    exclude = [k.lower() for k in cfg.get("exclude", ["qualifier", "open", "regional"])]
    favs = {str(a).lower(): d for d, al in (cfg.get("favourite_teams") or {}).items()
            for a in [d] + list(al or [])}

    raw = []
    for state in ("running", "upcoming"):
        raw += _get(headers, f"tournaments/{state}", {})

    series = {}
    for t in raw:
        if not t.get("begin_at"):
            continue
        serie, league = t.get("serie") or {}, t.get("league") or {}
        name = " ".join(x for x in [league.get("name"), serie.get("full_name") or serie.get("name")] if x) \
            or t.get("name", "Rocket League")
        lname = name.lower()
        tier = str(t.get("tier") or "?").lower()
        if any(k in lname for k in exclude) and not any(k in lname for k in include):
            continue
        if tier not in tiers and not any(k in lname for k in include):
            continue
        key = serie.get("id") or t["id"]
        e = series.setdefault(key, {"name": name, "begin": _dt(t["begin_at"]), "end": _dt(t.get("end_at")),
                                    "prize": t.get("prizepool"), "teams": set()})
        e["begin"] = min(e["begin"], _dt(t["begin_at"]))
        if t.get("end_at"):
            e["end"] = max(e["end"] or _dt(t["end_at"]), _dt(t["end_at"]))
        e["teams"].update(x.get("name", "") for x in (t.get("teams") or []) if isinstance(x, dict))

    events = []
    for key, e in series.items():
        mine = sorted({favs[n.lower()] for n in e["teams"] if n.lower() in favs})
        events.append(Event(
            id=f"rl-{key}", sport="rl", title=e["name"], start=e["begin"], end=e["end"],
            competition="Rocket League",
            detail=" · ".join(x for x in [f"{len(e['teams'])} teams" if e["teams"] else "",
                                          f"Your teams: {', '.join(mine)}" if mine else ""] if x),
            url="https://liquipedia.net/rocketleague/", all_day=True,
            tags=[f"serie-{key}"] + (["fav"] if mine else []),
        ))

    # Matches for the next few days of those events (grand final ping, digest lines)
    if series:
        horizon = datetime.now(timezone.utc) + timedelta(days=cfg.get("match_days_ahead", 4))
        try:
            ms = []
            for state in ("running", "upcoming"):
                ms += _get(headers, f"matches/{state}",
                           {"filter[serie_id]": ",".join(str(k) for k in series)})
            for m in ms:
                when = _dt(m.get("begin_at") or m.get("scheduled_at"))
                if not when or when > horizon:
                    continue
                teams = [((o or {}).get("opponent") or {}) for o in (m.get("opponents") or [])]
                names = [short_team(t.get("name") or "TBD") for t in teams] + ["TBD", "TBD"]
                rnd = (m.get("name") or "").split(":")[0].strip() if ":" in (m.get("name") or "") else ""
                mine = [favs[t.get("name", "").lower()] for t in teams if t.get("name", "").lower() in favs]
                events.append(Event(
                    id=f"rlm-{m['id']}", sport="rl", title=f"{names[0]} vs {names[1]}", start=when,
                    competition=series.get(m.get("serie_id"), {}).get("name", "Rocket League"),
                    url=next((s.get("raw_url") for s in (m.get("streams_list") or []) if s.get("main")),
                             "https://www.twitch.tv/rocketleague"),
                    tags=["match", f"serie-{m.get('serie_id')}", f"pid:{m['id']}"]
                         + ([f"round:{rnd}"] if rnd else [])
                         + ([f"bo:{m['number_of_games']}"] if m.get("number_of_games") else [])
                         + (["fav"] + [f"team:{x}" for x in mine] if mine else [])
                         + (["live"] if m.get("status") == "running" else []),
                ))
        except Exception as exc:
            log.warning("RL match lookup failed: %s", str(exc).split("?")[0][:150])
    log.info("Rocket League: %d events, %d matches", len(series),
             sum(1 for e in events if "match" in e.tags))
    return events
