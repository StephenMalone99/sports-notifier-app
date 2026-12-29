"""Phone alerts via ntfy. Designed to run every 10 minutes (GitHub Actions or your PC).
Every run is a quick check - nothing waits inside a run, so runs never queue.

Sends:
  * a morning digest (once a day, at `daily_digest_time`) of today's events
    and tournaments starting tomorrow
  * a reminder before each Liverpool kick-off

Already-sent alerts are remembered in state/sent.json so nothing repeats.
"""
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

from . import enrich
from .collect import ROOT, collect, load_config
from .keystore import get_secret
from .format import (HIGH, LOW, NORMAL, Alert, dash, join, ordinal, short_comp,
                     short_round, short_team, surname)
from .models import Event

STATE = ROOT / "state" / "sent.json"
ICON = {"cs2": "video_game", "darts": "dart", "liverpool": "soccer", "f1": "checkered_flag", "rl": "red_car"}
log = logging.getLogger("notifier")
SLACK = timedelta(minutes=5)   # reminders go out lead..lead+5 min before (runs are every 10 min)


def _load_state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


def _save_state(state: dict):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat()
    state = {k: v for k, v in state.items() if v.split("|")[-1] >= cutoff}
    STATE.parent.mkdir(exist_ok=True)
    STATE.write_text(json.dumps(state, indent=2), encoding="utf-8")


PRIORITY = {"min": 1, "low": 2, "default": 3, "high": 4, "max": 5, "urgent": 5}


def _seq(key: str) -> str:
    """ntfy sequence ids: letters, digits, - and _ only, max 64 chars."""
    return re.sub(r"[^A-Za-z0-9_-]", "-", key)[:64]


def _action(a):
    """(label, url) -> a view button; a dict is passed through (e.g. an http button)."""
    if isinstance(a, dict):
        return a
    label, url = a
    return {"action": "view", "label": label, "url": url, "clear": False} if url else None


def push(cfg, title: str, body: str, tags: str = "", click: str = "", priority: str = "default",
         actions=None, seq: str = None, at: datetime = None):
    """Publish one notification.

    Normally uses ntfy's JSON API. With `at` (deliver later) and/or `seq` (a
    sequence id), uses ntfy's URL form instead: POST /<topic>/<seq>?title=...&at=...
    - the only form where publishing again with the same seq REPLACES a scheduled
    message (tested on ntfy.sh 16 Dec 2026; the JSON form ignored it)."""
    topic = get_secret("NTFY_TOPIC")
    if not topic:
        log.warning("NTFY_TOPIC not set — would have sent: %s", title)
        return False
    server = cfg.get("notifications", {}).get("ntfy_server", "https://ntfy.sh").rstrip("/")
    acts = [x for x in (_action(a) for a in (actions or [])) if x][:3]
    if seq or at:
        params = {"title": title, "priority": str(PRIORITY.get(priority, 3))}
        if tags:
            params["tags"] = tags
        if click:
            params["click"] = click
        if at:
            params["at"] = str(int(at.timestamp()))
        if acts:   # ntfy's short button format: "view, Label, url; http, Label, url, method=POST, body=x"
            params["actions"] = "; ".join(
                f"{a['action']}, {a['label']}, {a['url']}"
                + (f", method={a['method']}" if a.get("method") else "")
                + (f", body={a['body']}" if a.get("body") else "")
                for a in acts)
        url, kw = f"{server}/{topic}/{_seq(seq or title)}", {"params": params,
                                                          "data": (body or " ").encode("utf-8")}
    else:
        msg = {"topic": topic, "title": title, "message": body or " ",
               "priority": PRIORITY.get(priority, 3)}
        if tags:
            msg["tags"] = [t for t in tags.split(",") if t]
        if click:
            msg["click"] = click
        if acts:
            msg["actions"] = acts
        url, kw = server, {"json": msg}
    for attempt in range(3):   # ntfy.sh occasionally drops a connection - retry before giving up
        try:
            r = requests.post(url, timeout=20, **kw)
            r.raise_for_status()
            return True
        except requests.RequestException as exc:
            log.warning("ntfy send failed (try %d/3) for %r: %s", attempt + 1, title,
                        type(exc).__name__)
            if attempt < 2:
                time.sleep(10)
    return False   # not marked as sent, so the next run tries again


def cancel(cfg, key: str) -> bool:
    """Cancel a scheduled (not yet delivered) notification."""
    topic = get_secret("NTFY_TOPIC")
    server = cfg.get("notifications", {}).get("ntfy_server", "https://ntfy.sh").rstrip("/")
    try:
        return requests.delete(f"{server}/{topic}/{_seq(key)}", timeout=20).ok if topic else False
    except requests.RequestException:
        return False


def remind(cfg, key, title, start, lead, build, state, sent, now) -> None:
    """Reminder `lead` before `start`, handed to ntfy in advance so it lands on time.

    * up to `schedule_hours` ahead: scheduled on ntfy for exactly start - lead
      (if the time or matchup changes, it's re-published with the same id, which
      replaces the pending one - no duplicate)
    * once that time has passed, ntfy has delivered it: just marked as sent
    * not scheduled in time (new match, outage): sent immediately, as before
    `build()` makes the Alert - only called when something is actually sent."""
    if key in state:
        return
    remind_at = start - lead
    sk = f"sched-{key}"
    fingerprint = f"{remind_at.isoformat()}~{title}".replace("|", "/")
    prev = state.get(sk, "").rsplit("|", 1)[0]
    prev_at = datetime.fromisoformat(prev.split("~")[0]) if "~" in prev else None
    horizon = timedelta(hours=cfg.get("notifications", {}).get("schedule_hours", 12))

    if remind_at > now:                                   # still ahead: (re)schedule it
        if remind_at <= now + horizon and prev != fingerprint:
            a = build()
            if push(cfg, a.title, a.body, tags=a.emoji, click=a.click, priority=a.priority,
                    actions=a.actions, seq=key, at=remind_at):
                state[sk] = f"{fingerprint}|{now.isoformat()}"
                log.info("Scheduled %s for %s", key, remind_at.strftime("%a %H:%M UTC"))
        return

    if not (now < start <= now + lead + SLACK):           # too late to remind
        return
    if prev_at and prev_at <= now:                        # ntfy delivered it at prev_at
        state[key] = prev_at.isoformat()
        state.pop(sk, None)
        return
    if prev_at:                                           # still pending for a later time: replace
        cancel(cfg, key)
    a = build()
    if push(cfg, a.title, a.body, tags=a.emoji, click=a.click, priority=a.priority,
            actions=a.actions, seq=key):
        state[key] = now.isoformat()
        sent.append(key)
    state.pop(sk, None)


def send(cfg, alert: Alert, state: dict, sent: list, now) -> bool:
    """Send an Alert once: skipped if its key is already in state."""
    if alert.key in state:
        return False
    ok = push(cfg, alert.title, alert.body, tags=alert.emoji, click=alert.click,
              priority=alert.priority, actions=alert.actions)
    if ok:
        state[alert.key] = now.isoformat()
        sent.append(alert.key)
        if alert.key.startswith("res-"):
            try:
                from . import ask
                ask.remember_result(alert, now)
            except Exception as exc:
                log.info("recap store skipped: %s", exc)
    return ok


def ask_buttons(cfg, *cmds) -> list:
    """Tap buttons that send a command to your ask topic (e.g. 'Week', 'Results')."""
    topic = get_secret("NTFY_TOPIC")
    if not topic or not cfg.get("ask", {}).get("buttons", True):
        return []
    server = cfg.get("notifications", {}).get("ntfy_server", "https://ntfy.sh").rstrip("/")
    return [{"action": "http", "label": c.title(), "url": f"{server}/{topic}-ask",
             "method": "POST", "body": c, "clear": True} for c in cmds][:3]


def _digest_time(cfg) -> tuple[int, int]:
    nc = cfg.get("notifications", {})
    t = str(nc.get("daily_digest_time") or f"{nc.get('daily_digest_hour', 9)}:00")
    h, _, m = t.partition(":")
    return int(h), int(m or 0)


def _repeat_time(cfg, day) -> tuple[int, int] | None:
    """When to send the day's games again (later at weekends), or None if switched off."""
    nc = cfg.get("notifications", {})
    t = nc.get("daily_repeat_time_weekend" if day.weekday() >= 5 else "daily_repeat_time")
    if not t:
        return None
    h, _, m = str(t).partition(":")
    return int(h), int(m or 0)


def _digest_repeat(cfg, events, state, now, local, tz) -> list:
    """The day's remaining games once more, later in the morning, so they're at the
    top of the lock screen after waking up rather than under the overnight alerts."""
    at = _repeat_time(cfg, local.date())
    key = f"digest2-{local.date().isoformat()}"
    if not at or key in state:
        return []
    late = (local.hour * 60 + local.minute) - (at[0] * 60 + at[1])
    if not 0 <= late <= 180:                 # not yet, or too late in the day to be useful
        return []
    first = state.get(f"digest-{local.date().isoformat()}")
    if first and now - datetime.fromisoformat(first) < timedelta(minutes=45):
        state[key] = now.isoformat()         # the summary itself was late and only just went out
        return []
    left = [e for e in events if e.all_day or e.start > now]
    body = build_digest(left, local.date(), tz,
                        players=cfg.get("darts", {}).get("results_players", []))
    today = (body or "").split("\nTomorrow: ")[0]
    if not re.search(r"^\d\d:\d\d  ", today, flags=re.M):   # no games left today
        state[key] = now.isoformat()
        return []
    # its own tag (not "calendar"), so a phone shortcut can still fetch just the 07:30 summary
    if push(cfg, f"Still to come today · {local:%a %d %b}", body, tags="sunny", priority=HIGH,
            actions=ask_buttons(cfg, "week", "results")):
        state[key] = now.isoformat()
        return [key]
    return []                                # send failed: the next run tries again


def _tag(e: Event, prefix: str) -> str:
    return next((x[len(prefix):] for x in e.tags if x.startswith(prefix)), "")


def _day_of(e: Event, day, tz) -> str:
    first = e.start.astimezone(tz).date()
    last = (e.end or e.start).astimezone(tz).date()
    total = (last - first).days + 1
    return f"day {(day - first).days + 1} of {total}" if total > 1 else "one day"


def build_digest(events: list[Event], day, tz, players=(), max_lines: int = 70) -> str | None:
    """Morning summary for `day`: one line per item, only sections with something on."""

    def on(e, d):
        s = e.start.astimezone(tz).date()
        f = (e.end or e.start).astimezone(tz).date()
        return s <= d <= f

    t = lambda e: e.start.astimezone(tz).strftime("%H:%M")
    vs = lambda title: title.replace(" vs ", " v ")
    sections = []

    star = lambda e: "★ " if "fav" in e.tags else ""

    # CS2: every match today at the events your teams are playing in (★ = your team)
    today_cs = sorted([e for e in events if e.sport == "cs2" and "match" in e.tags
                       and ("fav" in e.tags or "favevent" in e.tags)
                       and e.start.astimezone(tz).date() == day], key=lambda e: e.start)
    shown_series = set()
    for sid in dict.fromkeys(_tag(e, "serie-") for e in today_cs):
        ms = [e for e in today_cs if _tag(e, "serie-") == sid]
        shown_series.add(sid)
        lines = [f"CS2 · {short_comp(ms[0].competition)}"]
        for e in ms[:12]:
            bo = _tag(e, "bo:")
            lines.append(f"{t(e)}  {star(e)}{vs(e.title)}" + (f" · Bo{bo}" if bo else ""))
        if len(ms) > 12:
            lines.append(f"…and {len(ms) - 12} more")
        sections.append(lines)
    # other tracked events running today (no team of yours there): one line
    others = [e for e in events if e.sport == "cs2" and e.all_day and on(e, day)
              and _tag(e, "serie-") not in shown_series]
    if others:
        sections.append(["CS2 also on: " + ", ".join(
            f"{short_comp(e.title)} ({_day_of(e, day, tz)})" for e in others[:4])])

    # Football: every Premier League and Champions League game today (★ = Liverpool)
    games = sorted([e for e in events if e.sport in ("football", "liverpool") and on(e, day)
                    and "postponed" not in e.tags], key=lambda e: e.start)
    for comp in dict.fromkeys(short_comp(e.competition) for e in games):
        ms = [e for e in games if short_comp(e.competition) == comp]
        lines = [comp]
        for e in ms[:12]:
            lfc = e.sport == "liverpool"
            lines.append(f"{t(e)}  {'★ ' if lfc else ''}{vs(e.title)}"
                         + (f" · {_tag(e, 'tv:')}" if lfc and _tag(e, "tv:") else ""))
        sections.append(lines)

    # F1: today's sessions under the Grand Prix name
    f1 = [e for e in events if e.sport == "f1" and on(e, day)]
    for gp in dict.fromkeys(e.title.split(" - ")[0] for e in f1):
        mine = [e for e in f1 if e.title.startswith(gp)]
        sections.append([f"F1 · {short_comp(gp)}"] + [f"{t(e)}  {_tag(e, 'session:')}" for e in mine])

    # Rocket League: events on, with finals and your teams' matches
    rl_on = [e for e in events if e.sport == "rl" and e.all_day and on(e, day)]
    if rl_on:
        lines = [f"Rocket League · {short_comp(e.title)} ({_day_of(e, day, tz)})" for e in rl_on[:2]]
        for m in sorted((m for m in events if m.sport == "rl" and "match" in m.tags
                         and m.start.astimezone(tz).date() == day
                         and ("fav" in m.tags or "final" in _tag(m, "round:").lower())),
                        key=lambda m: m.start)[:4]:
            lines.append(f"{t(m)}  {vs(m.title)}" + (f" · {_tag(m, 'round:')}" if _tag(m, "round:") else ""))
        sections.append(lines)

    # Darts: every match-up today at the PDC event(s) (★ = one of your players)
    d_events = [e for e in events if e.sport == "darts" and "match" not in e.tags and on(e, day)]
    if d_events:
        surnames = [p.split()[-1].lower() for p in players]
        today_d = sorted([m for m in events if m.sport == "darts" and "match" in m.tags
                          and m.start.astimezone(tz).date() == day], key=lambda m: m.start)
        for e in d_events:
            head = (f"Darts · {short_comp(e.title)} ({_day_of(e, day, tz)})" if e.all_day
                    else f"Darts · {short_comp(e.title.replace(' - ', ' · '))} · {t(e)}")
            lines = [head]
            for m in today_d[:16]:
                rnd = short_round(_tag(m, "round:"))
                pair = " v ".join(surname(x) for x in m.title.split(" vs "))
                mine = any(sn in m.title.lower() for sn in surnames)
                lines.append(f"{t(m)}  {'★ ' if mine else ''}{pair}" + (f" · {rnd}" if rnd else ""))
            if len(today_d) > 16:
                lines.append(f"…and {len(today_d) - 16} more")
            today_d = []                       # list them once, under the first event
            sections.append(lines)

    if not sections:
        return None

    # Tomorrow, on one line: your matches, Liverpool, F1 sessions, events starting
    tomorrow = day + timedelta(days=1)
    soon = []
    for e in sorted(events, key=lambda e: e.start):
        if e.start.astimezone(tz).date() != tomorrow:
            continue
        if e.all_day:
            soon.append(f"{short_comp(e.title)} starts")
        elif e.sport == "f1":
            soon.append(f"{t(e)} F1 {_tag(e, 'session:')}")
        elif e.sport == "liverpool" or ("fav" in e.tags and "match" in e.tags):
            soon.append(f"{t(e)} {vs(e.title)}")
        elif e.sport == "darts" and "match" not in e.tags:
            soon.append(f"{t(e)} {short_comp(e.title.split(' - ')[0])}")

    lines = []
    for sec in sections:
        lines += sec + [""]
    if soon:
        lines.append("Tomorrow: " + " · ".join(soon[:5]))
    lines = lines[:max_lines]
    while lines and not lines[-1]:
        lines.pop()
    body = "\n".join(lines)
    if len(body.encode()) > 3800:                # ntfy's limit is 4096 bytes per message
        body = body.encode()[:3700].decode("utf-8", "ignore").rsplit("\n", 1)[0] + "\n…full list on the dashboard"
    return body


def run(now: datetime | None = None, events: list[Event] | None = None):
    cfg = load_config()
    tz = ZoneInfo(cfg.get("timezone", "Europe/Dublin"))
    now = now or datetime.now(timezone.utc)
    local = now.astimezone(tz)
    status = {}
    if events is None:
        payload = collect(cfg)
        status = payload["status"]
        for name, s in payload["status"].items():
            print(f"{name:10} {'OK  ' + str(s['count']) + ' events' if s['ok'] else 'FAILED  ' + s['error']}")
        events = [Event.from_dict(d) for d in payload["events"]]
        print("Next up:")
        for e in events[:12]:
            print(f"  {e.start.astimezone(tz):%a %d %b %H:%M}  [{e.sport}] {'★ ' if 'fav' in e.tags else ''}{e.title}")
        favs = [e for e in events if "fav" in e.tags and "match" in e.tags]
        print(f"Favourite-team matches: {len(favs)}")
        for e in favs[:8]:
            print(f"  {e.start.astimezone(tz):%a %d %b %H:%M}  {e.title}  ({e.competition})")
    state = _load_state()
    sent = []
    sent += _timing(cfg, state, now, local)

    # 0) Questions sent from your phone ("today", "week"...) and newly announced events
    from . import ask
    sent += ask.handle(cfg, events, state, now, tz, push)
    sent += _new_events(cfg, events, state, now, tz)

    # 1a) Time changes and postponements (before reminders, so a moved match
    #     gets a fresh reminder for its new time)
    sent += _changes(cfg, events, state, now, tz)

    # 1b) Favourite CS2 team reminders (and every match at their events)
    lead = timedelta(minutes=cfg.get("cs2", {}).get("remind_minutes_before", 60))
    for e in events:
        if "match" not in e.tags or not ("fav" in e.tags or "favevent" in e.tags):
            continue

        def build(e=e):
            form = [f"{name} {f}" for tid, name in _tids(e) if (f := enrich.cs2_form(tid))]
            return Alert(
                key=f"fav-{e.id}", title=f"{e.title} · {e.start.astimezone(tz):%H:%M}",
                lines=[_cs2_context(e), "Form: " + " · ".join(form) if form else ""],
                emoji="video_game", click=e.url,
                priority=HIGH if "fav" in e.tags else NORMAL,      # your teams buzz, others don't
                actions=_cs2_actions(e))
        remind(cfg, f"fav-{e.id}", e.title, e.start, lead, build, state, sent, now)

    # 1c) F1 session reminders
    fc = cfg.get("f1", {})
    lead = timedelta(minutes=fc.get("remind_minutes_before", 60))
    remind_sessions = set(fc.get("remind", ["Qualifying", "Sprint", "Race"]))
    for e in events:
        if e.sport != "f1" or _tag(e, "session:") not in remind_sessions:
            continue

        def build(e=e):
            rnd = e.competition.replace("F1 ", "").split(" · ")[0]          # "Round 19"
            return Alert(
                key=f"f1-{e.id}",
                title=f"{short_comp(e.title.split(' - ')[0])} · {_tag(e, 'session:')} · "
                      f"{e.start.astimezone(tz):%H:%M}",
                lines=[join(e.detail, rnd), f"TV: {_tag(e, 'tv:')}" if _tag(e, "tv:") else ""],
                emoji="checkered_flag", click=F1_TIMING, priority=HIGH,
                actions=[("Live timing", F1_TIMING)])
        remind(cfg, f"f1-{e.id}", e.title, e.start, lead, build, state, sent, now)

    # 1c1) Rocket League: your teams' matches and every final
    rlc = cfg.get("rl", {})
    lead = timedelta(minutes=rlc.get("remind_minutes_before", 60))
    for e in events:
        if e.sport != "rl" or "match" not in e.tags:
            continue
        rnd = _tag(e, "round:")
        if not ("fav" in e.tags or "final" in rnd.lower()):
            continue

        def build(e=e, rnd=rnd):
            bo = _tag(e, "bo:")
            return Alert(
                key=f"rl-{e.id}", title=f"{e.title} · {e.start.astimezone(tz):%H:%M}",
                lines=[join(short_comp(e.competition), rnd, f"Bo{bo}" if bo else "")],
                emoji="red_car", click=e.url, priority=HIGH, actions=[("Watch", e.url)])
        remind(cfg, f"rl-{e.id}", e.title, e.start, lead, build, state, sent, now)

    # 1c2) Darts: a heads-up before each session (afternoon / evening) of a PDC event
    sent += _darts_sessions(cfg, events, state, now, tz)

    # 1d) Results (optional)
    rc = cfg.get("results", {})
    if rc.get("enabled", True):
        from . import results
        from .sources.cs2 import _fav_aliases
        jobs = []
        if rc.get("liverpool", True):
            jobs.append(("liverpool", lambda: results.liverpool(cfg, now, state)))
        if rc.get("cs2_favourites", True):
            watch = _cs2_watch(events, state, now)
            series = {_tag(e, "serie-") for e in events
                      if "match" in e.tags and ("fav" in e.tags or "favevent" in e.tags)} - {"", "None"}
            jobs.append(("cs2", lambda: results.cs2(cfg, now, _fav_aliases(cfg.get("cs2", {})),
                                                    watch_ids=watch, events=events, tz=tz,
                                                    series=series)))
        if rc.get("f1", True):
            jobs.append(("f1", lambda: results.f1(cfg, now, tz, events=events)))
        if rc.get("darts", True):
            jobs.append(("darts", lambda: results.darts(cfg, now, events)))
        if rc.get("rl", True) and any(e.sport == "rl" for e in events):
            jobs.append(("rl", lambda: results.rl(cfg, now, events)))
        for name, job in jobs:
            try:
                for alert in job():
                    send(cfg, alert, state, sent, now)
            except Exception as exc:
                log.warning("%s results failed: %s", name, str(exc).split("?")[0][:150])

    # 1e) Health: tell me if a source keeps failing, or the darts calendar runs out
    if status:
        sent += _health(cfg, status, state, now, local)

    # 2) Morning digest
    digest_key = f"digest-{local.date().isoformat()}"
    if (local.hour, local.minute) >= _digest_time(cfg) and digest_key not in state:
        body = build_digest(events, local.date(), tz,
                            players=cfg.get("darts", {}).get("results_players", []))
        if body:
            if push(cfg, f"Today · {local:%a %d %b}", body, tags="calendar", priority=NORMAL,
                    actions=ask_buttons(cfg, "week", "results")):
                sent.append(digest_key)
        state[digest_key] = now.isoformat()  # mark done even if nothing was on

    # 2a) The same games again later in the morning
    sent += _digest_repeat(cfg, events, state, now, local, tz)

    _save_state(state)

    # 2b) Favourite CS2 matches around start time: running late / live now
    try:
        sent += _cs2_live_watch(cfg, events, state, now, tz)
    except Exception as exc:
        log.warning("CS2 live watch failed: %s", str(exc).split("?")[0][:150])
    _save_state(state)

    # 3) Liverpool kick-off reminder (sent once the line-ups are out)
    sent += _liverpool_reminders(cfg, events, state, now, tz)
    _save_state(state)
    return sent


def _liverpool_reminders(cfg, events, state, now, tz) -> list:
    """Kick-off alert with the starting XIs.

    A version without line-ups is scheduled on ntfy for 40 min before kick-off,
    so it arrives on time even if the runs stop. From ~75 min before, each run
    checks for line-ups: as soon as they're out, the scheduled one is cancelled
    and the line-ups version is sent instead."""
    lc = cfg.get("liverpool", {})
    want_lineups = lc.get("lineups", True)
    lead = timedelta(minutes=40 if want_lineups else lc.get("remind_minutes_before", 60))
    sent = []
    for e in events:
        key = f"ko-{e.id}"
        if e.sport != "liverpool" or key in state or "postponed" in e.tags:
            continue
        left = e.start - now

        def build(teams=None, e=e):
            code, md = _tag(e, "fdcomp:"), _tag(e, "md:")
            table = enrich.fd_table(code) if code in ("PL", "CL") else {}
            pos = [table.get(int(x))[0] if x.isdigit() and table.get(int(x)) else None
                   for x in (_tag(e, "hid:"), _tag(e, "aid:"))]
            positions = f"{ordinal(pos[0])} v {ordinal(pos[1])}" if all(pos) else ""
            lines = [join(short_comp(e.competition), f"MD{md}" if md else "", positions)]
            if teams:
                lines += [f"{short_team(t)}" + (f" ({f})" if f else "") + ": " + ", ".join(xi)
                          for t, f, xi in teams[:2]]
            elif want_lineups:
                lines.append("Line-ups not out yet")
            if _tag(e, "tv:"):
                lines.append(f"TV: {_tag(e, 'tv:')}")
            return Alert(key=key, title=f"{e.title} · {e.start.astimezone(tz):%H:%M}", lines=lines,
                         emoji="soccer", click=BBC_LFC, priority=HIGH,
                         actions=[("Match centre", BBC_LFC)])

        # Line-ups out before the fallback time? Send them now, cancel the fallback.
        if want_lineups and lead < left <= timedelta(minutes=75):
            from .lineups import fetch_lineups
            teams = None
            try:
                teams = fetch_lineups(e, lc.get("sportsapipro_team_id", 44))
            except Exception as exc:
                log.info("line-ups check failed: %s", str(exc).split("?")[0][:120])
            if teams:
                if f"sched-{key}" in state:
                    cancel(cfg, key)
                    state.pop(f"sched-{key}", None)
                send(cfg, build(teams), state, sent, now)
                continue
            print(f"Line-ups not out yet ({int(left.total_seconds() // 60)} min to kick-off) - will check next run")

        remind(cfg, key, e.title, e.start, lead, build, state, sent, now)
    return sent


def _cs2_live_watch(cfg, events, state, now, tz) -> list:
    """Favourite CS2 matches around start time, checked once per run (no waiting):
      * 'Live now' when PandaScore shows it running
      * 'Running late' once it's late_after_minutes past its time and not started,
        then 'Still not started' every 30 min (up to 3 more), so repeated
        delays keep you posted. New start times come from _changes ('Delayed')."""
    cc = cfg.get("cs2", {})
    if not cc.get("live_alerts", True):
        return []
    late_after = timedelta(minutes=cc.get("late_after_minutes", 10))
    sent = []
    for e in events:
        if not ("fav" in e.tags and "match" in e.tags):
            continue
        if "live" in e.tags:
            key = f"live-{e.id}"
            if key not in state and e.start >= now - timedelta(minutes=45):
                send(cfg, Alert(
                    key=key, title=f"LIVE: {e.title}",
                    lines=[_cs2_context(e), f"Started {e.start.astimezone(tz):%H:%M}"],
                    emoji="red_circle", click=e.url, priority=HIGH, actions=_cs2_actions(e),
                ), state, sent, now)
            continue
        overdue = now - e.start
        if overdue < late_after or overdue > timedelta(hours=3):
            continue
        key = f"late-{e.id}"
        count = int(state.get(f"latecount-{e.id}", "0|").split("|")[0])
        last = state.get(key)
        if count >= 4 or (last and now - datetime.fromisoformat(last) < timedelta(minutes=30)):
            continue
        mins = int(overdue.total_seconds() // 60)
        title = f"Running late: {e.title}" if count == 0 else f"Still not started: {e.title}"
        if push(cfg, title,
                f"Due {e.start.astimezone(tz):%H:%M} · {mins} min late\n"
                f"You'll get a ping when it goes live",
                tags="hourglass", click=e.url, actions=_cs2_actions(e)):
            state[key] = now.isoformat()
            # "count|timestamp" keeps the entry fresh for the 45-day state cleanup
            state[f"latecount-{e.id}"] = f"{count + 1}|{now.isoformat()}"
            sent.append(key)
    return sent


F1_TIMING = "https://www.formula1.com/en/timing/f1-live"
BBC_LFC = "https://www.bbc.co.uk/sport/football/teams/liverpool/scores-fixtures"


def _tids(e: Event) -> list:
    """[(pandascore team id, short name)] from a CS2 match event."""
    out = []
    for t in e.tags:
        if t.startswith("tid:"):
            _, tid, name = t.split(":", 2)
            out.append((tid, name))
    return out


def _cs2_context(e: Event) -> str:
    """'ESL Pro League S24 · Upper bracket final · Bo3'"""
    bo = _tag(e, "bo:")
    return join(short_comp(e.competition), _tag(e, "round:") or _tag(e, "stage:"),
                f"Bo{bo}" if bo else "")


def _cs2_actions(e: Event) -> list:
    acts = []
    if e.url and "hltv.org" not in e.url:
        acts.append(("Watch", e.url))
    acts.append(("HLTV", "https://www.hltv.org/matches"))
    return acts


def _new_events(cfg, events, state, now, tz) -> list:
    """'New CS2 event: IEM Kraków · 28 Jan – 8 Feb' the first time a tracked
    tournament appears. The very first run only records what's already known."""
    if not cfg.get("notifications", {}).get("new_events", True):
        return []
    tracked = [e for e in events if e.all_day and e.sport in ("cs2", "rl") and e.start > now - timedelta(days=1)]
    first_time = "newev-seeded" not in state
    state["newev-seeded"] = now.isoformat()
    sent = []
    label = {"cs2": "CS2", "rl": "Rocket League"}
    for e in sorted(tracked, key=lambda e: e.start):
        key = f"newev-{e.id}"
        if key in state:
            state[key] = now.isoformat()          # keep it from expiring while the event is listed
            continue
        if first_time:
            state[key] = now.isoformat()
            continue
        s, f = e.start.astimezone(tz), (e.end or e.start).astimezone(tz)
        dates = f"{s:%d %b}" + (f" – {f:%d %b}" if f.date() != s.date() else "")
        mine = e.detail.split("Your teams: ")[1] if "Your teams: " in e.detail else ""
        send(cfg, Alert(
            key=key, title=f"New {label[e.sport]} event: {short_comp(e.title)}",
            lines=[join(dates, _tag(e, "tier-").upper() and f"Tier {_tag(e, 'tier-').upper()}"),
                   f"Your teams: {mine}" if mine else ""],
            emoji="sparkles", click=e.url, priority=HIGH if mine else LOW,
        ), state, sent, now)
    return sent


PDC = "https://www.pdc.tv/"


def _darts_sessions(cfg, events, state, now, tz) -> list:
    """'Hungarian Darts Trophy · Evening session · 19:00' with the round, number of
    matches and your players' match-ups, ~30 min before each session starts."""
    dc = cfg.get("darts", {})
    if not dc.get("session_alerts", True):
        return []
    lead = timedelta(minutes=dc.get("remind_minutes_before", 30))
    players = [p.split()[-1].lower() for p in dc.get("results_players", [])]
    by_event = {}
    for m in sorted((e for e in events if e.sport == "darts" and "match" in e.tags), key=lambda e: e.start):
        by_event.setdefault(_tag(m, "dt:") or m.competition, []).append(m)
    sent = []
    for name, ms in by_event.items():
        sessions = []                      # a gap of 2h+ between matches starts a new session
        for m in ms:
            if sessions and m.start - sessions[-1][-1].start <= timedelta(hours=2):
                sessions[-1].append(m)
            else:
                sessions.append([m])
        for sess in sessions:
            first = sess[0].start
            key = f"dsess-{name.lower().replace(' ', '-')}-{first:%Y%m%dT%H%M}"
            local = first.astimezone(tz)
            label = "Afternoon session" if local.hour < 17 else "Evening session"
            title = f"{short_comp(name)} · {label} · {local:%H:%M}"

            def build(sess=sess, key=key, title=title):
                rounds = list(dict.fromkeys(short_round(_tag(m, "round:")) for m in sess if _tag(m, "round:")))
                mine = [m for m in sess if any(p in m.title.lower() for p in players)]
                picks = " · ".join(
                    f"{' v '.join(surname(x) for x in m.title.split(' vs '))} {m.start.astimezone(tz):%H:%M}"
                    for m in mine[:3])
                return Alert(
                    key=key, title=title,
                    lines=[join(" / ".join(rounds), f"{len(sess)} matches"),
                           f"Your players: {picks}" if picks else ""],
                    emoji="dart", click=PDC, priority=HIGH if mine else NORMAL, actions=[("PDC", PDC)])
            # the title lists the players, so a changed order of play re-publishes it
            remind(cfg, key, title + "".join(m.title for m in sess), first, lead, build, state, sent, now)
    return sent


def _cs2_watch(events, state, now) -> list[str]:
    """PandaScore ids of favourite matches that have started but whose result
    hasn't been sent: from this run's events, plus anything we reminded about
    in the last day (a finished match drops out of the upcoming list)."""
    ids = []
    for e in events:
        if "fav" in e.tags and e.id.startswith("cs2m-") and e.start <= now:
            ids.append(e.id[5:])
    cutoff = (now - timedelta(hours=24)).isoformat()
    for k, v in state.items():
        if k.startswith("fav-cs2m-") and v >= cutoff:
            ids.append(k[9:])
    return [i for i in dict.fromkeys(ids) if f"res-cs2-{i}" not in state]


def _watched(cfg, e: Event) -> bool:
    if e.sport == "liverpool":
        return True
    if e.sport == "cs2":
        return "fav" in e.tags and "match" in e.tags
    if e.sport == "f1":
        return _tag(e, "session:") in set(cfg.get("f1", {}).get("remind", ["Qualifying", "Sprint", "Race"]))
    return False


def _changes(cfg, events, state, now, tz) -> list:
    """Ping when a watched match/session moves by 15+ minutes, or Liverpool is postponed.
    The first time an event is seen its start time is just remembered (no alert)."""
    if not cfg.get("notifications", {}).get("time_changes", True):
        return []
    threshold = timedelta(minutes=cfg.get("notifications", {}).get("time_change_minutes", 15))
    fmt = lambda d: d.astimezone(tz).strftime("%a %d %b, %H:%M")
    sent = []
    for e in events:
        if not _watched(cfg, e):
            continue
        # Postponed / suspended (Liverpool)
        if "postponed" in e.tags:
            key = f"postponed-{e.id}"
            if key not in state and e.start > now - timedelta(days=1):
                if push(cfg, f"Postponed: {e.title}",
                        f"Was {fmt(e.start)} · new date TBC\n{short_comp(e.competition)}",
                        tags="warning", click=e.url, priority="high"):
                    state[key] = now.isoformat()
                    sent.append(key)
            continue
        key = f"start-{e.id}"
        if "live" in e.tags:               # already under way: the "Live now" ping covers it
            state[key] = e.start.isoformat()
            continue
        prev = state.get(key)
        state[key] = e.start.isoformat()
        if not prev:
            continue                                   # first sighting: just remember it
        old = datetime.fromisoformat(prev)
        if abs(e.start - old) < threshold or e.start < now - timedelta(minutes=30):
            continue
        later = e.start > old
        same_day = e.start.astimezone(tz).date() == old.astimezone(tz).date()
        new_t = f"{e.start.astimezone(tz):%H:%M}" if same_day else fmt(e.start)
        old_t = f"{old.astimezone(tz):%H:%M}" if same_day else fmt(old)
        if push(cfg, f"{'Delayed' if later else 'Moved earlier'}: {e.title}",
                f"Now {new_t} (was {old_t})\n{short_comp(e.competition)}",
                tags="alarm_clock", click=e.url, priority="high"):
            sent.append(f"moved-{e.id}")
        # A fresh reminder for the new time - unless it's within the hour, when
        # this "Delayed" ping already tells you the new time
        # (Liverpool always gets its kick-off ping, which carries the line-ups.)
        if e.sport == "liverpool" or e.start - now > timedelta(minutes=60):
            for prefix in ("ko-", "fav-", "f1-"):
                state.pop(f"{prefix}{e.id}", None)
        else:
            k = f"fav-{e.id}" if e.sport == "cs2" else f"f1-{e.id}"
            if f"sched-{k}" in state and k not in state:
                cancel(cfg, k)                       # don't let the old-time reminder fire
                state.pop(f"sched-{k}", None)
            state.setdefault(k, now.isoformat())
    return sent


def _timing(cfg, state, now, local) -> list:
    """Log how long since the previous run, and warn (once a day) if runs stopped
    for a while - e.g. the 10-minute timer is down and only GitHub's slow
    hourly backup is running."""
    import os
    trigger = os.environ.get("GITHUB_EVENT_NAME", "local")
    prev = state.get("lastrun")
    state["lastrun"] = now.isoformat()
    if not prev:
        return []
    gap = now - datetime.fromisoformat(prev)
    mins = int(gap.total_seconds() // 60)
    print(f"Run timing: previous run {mins} min ago (started by: {trigger})")
    limit = timedelta(minutes=cfg.get("notifications", {}).get("max_gap_minutes", 35))
    key = f"gap-{local.date().isoformat()}"
    if gap > limit and key not in state:
        if push(cfg, "Alerts were paused",
                f"No check ran for {mins} min (until {local:%H:%M}), so some alerts may have been late.\n"
                "If this keeps happening, check the 10-minute timer on cron-job.org.",
                tags="warning"):
            state[key] = now.isoformat()
            return [key]
    return []


def _health(cfg, status, state, now, local) -> list:
    """Alert when a source has been failing for over 90 minutes (once a day),
    and once a month when the darts calendar is about to run out."""
    sent = []
    for name, s in status.items():
        flag = f"failing-{name}"
        if s.get("ok"):
            state.pop(flag, None)
            continue
        first = state.setdefault(flag, now.isoformat())
        key = f"fail-{name}-{local.date().isoformat()}"
        if now - datetime.fromisoformat(first) >= timedelta(minutes=90) and key not in state:
            if push(cfg, f"Notifier problem: {name} not updating",
                    f"{s.get('error', 'unknown error')}\n\nCheck the latest run under GitHub → Actions.",
                    tags="warning", priority="high"):
                state[key] = now.isoformat()
                sent.append(key)
    try:
        from .sources import darts
        last = max((e.end or e.start) for e in darts.fetch({}))
        key = f"darts-calendar-{local:%Y-%m}"
        if last - now < timedelta(days=60) and key not in state:
            if push(cfg, "Update the darts calendar",
                    f"data/darts.yaml runs out on {last:%d %b %Y}. "
                    "Add next season's dates from pdc.tv/calendar.", tags="dart,memo"):
                state[key] = now.isoformat()
                sent.append(key)
    except Exception as exc:
        log.warning("darts calendar check failed: %s", exc)
    return sent


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    try:
        print("Sent:", run() or "nothing due")
    except Exception as exc:
        # Last resort: the whole run crashed - say so on the phone, then fail the job
        try:
            push(load_config(), "Notifier crashed",
                 f"{type(exc).__name__}: {str(exc)[:300]}\n\nCheck GitHub → Actions.",
                 tags="rotating_light", priority="high")
        finally:
            raise
