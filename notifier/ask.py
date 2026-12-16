"""Ask the notifier from your phone.

Publish a word to your private "ask" topic (your alert topic name + "-ask") in
the ntfy app, and the next run (within ~10 minutes) replies on your normal
alert topic:

    today      results so far today + what's still to come
    tomorrow   tomorrow's schedule
    week       the next 7 days: your teams, Liverpool, F1, darts, new events
    results    every result from the last 24 hours
    help       this list

The ask topic is derived from NTFY_TOPIC, so it's as private as that is and
needs no new secret. Results are remembered in state/recap.json for 2 days.
"""
import json
import logging
from datetime import datetime, timedelta, timezone

import requests

from .format import LOW, short_comp, short_round, surname
from .keystore import get_secret

log = logging.getLogger("notifier")
COMMANDS = {
    "today": "today", "now": "today", "recap": "today", "t": "today",
    "tomorrow": "tomorrow", "tmrw": "tomorrow",
    "week": "week", "next": "week", "upcoming": "week", "w": "week",
    "results": "results", "scores": "results", "r": "results",
    "help": "help", "?": "help",
}


def _recap_file():
    from .collect import ROOT
    return ROOT / "state" / "recap.json"


def remember_result(alert, now):
    """Called for every result alert sent, so 'today' / 'results' can list them."""
    path = _recap_file()
    try:
        items = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        items = []
    items.append({"at": now.isoformat(), "title": alert.title,
                  "line": next((l for l in alert.lines if l), "")})
    cutoff = (now - timedelta(days=2)).isoformat()
    items = [i for i in items if i["at"] >= cutoff][-60:]
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(items, indent=1), encoding="utf-8")


def _results_since(since):
    try:
        items = json.loads(_recap_file().read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return []
    return [i for i in items if i["at"] >= since.isoformat()]


def _tag(e, prefix):
    return next((t[len(prefix):] for t in e.tags if t.startswith(prefix)), "")


def _line(e, tz, with_day=False, players=()):
    """One schedule line for any event, e.g. '19:00  Spirit v M80 · Bo3'."""
    t = e.start.astimezone(tz)
    when = f"{t:%a %H:%M}" if with_day else f"{t:%H:%M}"
    vs = e.title.replace(" vs ", " v ")
    if e.sport == "f1":
        return f"{when}  F1 {_tag(e, 'session:')} · {short_comp(e.title.split(' - ')[0])}"
    if e.sport == "darts" and "match" in e.tags:
        pair = " v ".join(surname(x) for x in e.title.split(" vs "))
        rnd = short_round(_tag(e, "round:"))
        mine = any(p in e.title.lower() for p in players)
        return f"{when}  {'★ ' if mine else ''}{pair}" + (f" · {rnd}" if rnd else "")
    if e.sport in ("liverpool", "football"):
        return f"{when}  {'★ ' if e.sport == 'liverpool' else ''}{vs} · {short_comp(e.competition)}"
    if e.sport == "rl":
        return f"{when}  RL {vs}" + (f" · {_tag(e, 'round:')}" if _tag(e, "round:") else "")
    bo = _tag(e, "bo:")
    return f"{when}  {'★ ' if 'fav' in e.tags else ''}{vs}" + (f" · Bo{bo}" if bo else "")


def _mine(e, players, full=False):
    """Events worth listing: your teams, Liverpool, F1, your darts players, finals.
    full=True (today / tomorrow) also lists every match at your teams' CS2 events,
    every darts match-up and every Premier League / Champions League game."""
    if e.all_day:
        return False
    if e.sport in ("liverpool", "f1"):
        return True
    if "fav" in e.tags:
        return True
    if full and ("favevent" in e.tags or e.sport == "football"
                 or (e.sport == "darts" and "match" in e.tags)):
        return True
    if e.sport == "darts" and "match" in e.tags:
        return any(p in e.title.lower() for p in players) or "final" in _tag(e, "round:").lower()
    if e.sport == "rl" and "match" in e.tags:
        return "final" in _tag(e, "round:").lower()
    return False


def _schedule(events, start, end, tz, players, with_day=False, limit=12, full=False):
    picks = sorted((e for e in events if start <= e.start < end and _mine(e, players, full)),
                   key=lambda e: e.start)
    lines = [_line(e, tz, with_day, players) for e in picks[:limit]]
    if len(picks) > limit:
        lines.append(f"…and {len(picks) - limit} more")
    return lines


def _events_on(events, start, end):
    return [e for e in events if e.all_day and e.start < end and (e.end or e.start) >= start]


def answer(cmd, cfg, events, now, tz):
    """(title, body) for a command."""
    players = [p.split()[-1].lower() for p in cfg.get("darts", {}).get("results_players", [])]
    local = now.astimezone(tz)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    if cmd == "help":
        return "Ask me", ("Send one of these to your ask topic:\n"
                          "today · tomorrow · week · results · help\n"
                          "Replies arrive within ~10 minutes.")
    if cmd == "results":
        res = _results_since(now - timedelta(hours=24))
        body = "\n".join(f"{r['title']}" + (f" ({r['line']})" if r["line"] else "") for r in res[-15:])
        return "Results · last 24h", body or "No results in the last 24 hours."
    if cmd == "today":
        done = [f"✓ {r['title']}" for r in _results_since(midnight)]
        coming = _schedule(events, now, midnight + timedelta(days=1), tz, players, limit=30, full=True)
        on = [short_comp(e.title) for e in _events_on(events, now, midnight + timedelta(days=1))]
        parts = []
        if done:
            parts.append("So far\n" + "\n".join(done[-10:]))
        if coming:
            parts.append("Still to come\n" + "\n".join(coming))
        if on:
            parts.append("On today: " + ", ".join(on[:5]))
        return f"Today · {local:%a %d %b}", "\n\n".join(parts) or "Nothing on today."
    if cmd == "tomorrow":
        s, e = midnight + timedelta(days=1), midnight + timedelta(days=2)
        lines = _schedule(events, s, e, tz, players, limit=30, full=True)
        on = [short_comp(x.title) for x in _events_on(events, s, e)]
        body = "\n".join(lines) + (("\n\n" if lines else "") + "On: " + ", ".join(on[:5]) if on else "")
        return f"Tomorrow · {s:%a %d %b}", body or "Nothing on tomorrow."
    if cmd == "week":
        end = midnight + timedelta(days=8)
        lines = _schedule(events, now, end, tz, players, with_day=True, limit=18)
        starts = [f"{x.start.astimezone(tz):%a} {short_comp(x.title)} starts"
                  for x in sorted(events, key=lambda x: x.start)
                  if x.all_day and now <= x.start < end]
        body = "\n".join(lines) + (("\n\nNew events: " if lines else "New events: ") + " · ".join(starts[:6])
                                   if starts else "")
        return f"Week ahead · from {local:%a %d %b}", body or "Nothing in the next 7 days."
    return "Ask me", f"Didn't understand that. Try: today · tomorrow · week · results"


def handle(cfg, events, state, now, tz, push) -> list:
    """Read new messages on the ask topic and reply to each command."""
    if not cfg.get("ask", {}).get("enabled", True):
        return []
    topic = get_secret("NTFY_TOPIC")
    if not topic:
        return []
    server = cfg.get("notifications", {}).get("ntfy_server", "https://ntfy.sh").rstrip("/")
    since = state.get("ask-since", "").split("|")[0] or "30m"
    try:
        r = requests.get(f"{server}/{topic}-ask/json", params={"poll": "1", "since": since}, timeout=20)
        r.raise_for_status()
        msgs = [json.loads(l) for l in r.text.splitlines() if l.strip()]
    except Exception as exc:
        log.info("ask topic check skipped: %s", type(exc).__name__)
        return []
    msgs = [m for m in msgs if m.get("event") == "message"]
    sent = []
    for m in msgs[-3:]:                              # at most 3 replies per run
        word = (m.get("message") or "").strip().lower().split(" ")[0] if m.get("message") else ""
        cmd = COMMANDS.get(word, "unknown")
        title, body = answer(cmd, cfg, events, now, tz)
        if len(body.encode()) > 3800:
            body = body.encode()[:3700].decode("utf-8", "ignore").rsplit("\n", 1)[0] + "\n…more on the dashboard"
        from .notify import ask_buttons
        more = [c for c in ("today", "week", "results") if c != cmd]
        if push(cfg, title, body, tags="speech_balloon", priority="default",
                actions=ask_buttons(cfg, *more)):
            sent.append(f"ask-{m.get('id')}")
    if msgs:
        state["ask-since"] = f"{msgs[-1]['id']}|{now.isoformat()}"
    elif "ask-since" in state:
        state["ask-since"] = f"{state['ask-since'].split('|')[0]}|{now.isoformat()}"
    return sent
