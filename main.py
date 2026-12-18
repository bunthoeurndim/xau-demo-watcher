#!/usr/bin/env python3
"""Loop daemon: XAU/USD demo watcher + demo trader, Homedroid edition.

Replaces the Muse cron (xau-demo-trader, every 15 min) with a
long-running process on the phone. Every 15 minutes, waking 45s after
the M15 bar close (v1.1.10, so the just-closed bar processes in the
same cycle), it runs one watcher check then one demo-trader check, exactly
as the cron did:
  1. exness_watcher.py -- Mon-Fri all day plus the Sat 00:00-05:15
     tail (Prime entries 18:00-24:00, Asia entries 07:00-16:00,
     setups/exits outside those hours); weekend daytime the watcher
     skips without spending an API call.
  2. auto_trader.py --config config_demo.json --tag demo -- places a
     DEMO order only when a new demo entry appears (risk gate on).

Plus, Tue-Sat at 08:00 Asia/Phnom_Penh, it runs the watcher digest
(exness_watcher.py --digest) -- the morning demo daily report that the
xau-morning-digest cron used to send.

Health endpoint: GET /health on $PORT (default 3000) returns JSON
{status, last_run, last_successful_run, last_bar, pending, active,
strategies, state_version, state_updated_at, digest_date, mode,
version, error, runs, chart_key_present, chart_snapshots_today,
chart_snapshots_cap, chart_last_snapshot_at, ws_connected,
ws_last_event_at}. The chart fields show snapshot utilization only
(key presence, never the key value); the ws fields show the Server
Events instant-exit listener state. The
VM fallback
watchdog (watchdog.py) polls this endpoint: if there is no successful
run in >30 min during prime hours, the phone is stale and the VM
takes over (see README, "Fallback"). The health payload contains no
credentials, no prices and no account details -- only run timing and
pending/active booleans -- so publishing it is safe.
After every successful run the daemon writes a state sync snapshot
(sync.py) and, if STATE_SYNC_REPO/STATE_SYNC_TOKEN are set, pushes it
to the separate data repo so the VM fallback can load the phone's
latest state before taking over.

State/log live in $DATA_DIR (default ~/.xau-demo-watcher), OUTSIDE the
code dir, so a Homedroid redeploy does not wipe them. Never run this
in live mode at the same time as the VM cron -- that would double-place
demo orders and double-send alerts.

Usage:
  python3 main.py [--dry-run] [--once] [--force]
  --dry-run  watcher prints alerts, trader prints would-place; nothing
             is sent to Telegram and no orders are placed.
  XAU_FORCE_LIVE=1  env: force live mode even when --dry-run is passed.
             (Homedroid bakes the launch command at deployment creation;
             the dashboard Start command field does not change it.)
  --once     run one check (plus digest if due) and exit -- for testing
             and for cron-style use.
  --force    run the watcher even outside prime hours (first init).
"""
import argparse
import json
import os
import signal
import sys
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

try:
    from zoneinfo import ZoneInfo
    PP = ZoneInfo("Asia/Phnom_Penh")
except Exception:
    from datetime import timezone
    PP = timezone(timedelta(hours=7))

from exness_client import data_dir  # noqa: E402
import exness_watcher as watcher  # noqa: E402
import auto_trader as trader  # noqa: E402
from telegram import send_telegram  # noqa: E402
from sync import state_version as _state_version, write_snapshot  # noqa: E402

VERSION = "1.1.14-homedroid"
STATUS = {"status": "starting", "last_run": None,
          "last_successful_run": None, "last_bar": None,
          "pending": None, "active": None,
          "strategies": {"prime": {"pending": None, "active": None,
                                   "active_count": 0},
                         "asia": {"pending": None, "active": None,
                                  "active_count": 0}},
          "active_count": 0,
          "state_version": None, "state_updated_at": None,
          "digest_date": None,
          "mode": "live", "version": VERSION,
          "error": None, "runs": 0,
          "chart_key_present": False,
          "chart_snapshots_today": 0,
          "chart_snapshots_cap": watcher.CHART_DAILY_CAP,
          "chart_last_snapshot_at": None,
          "ws_connected": False, "ws_last_event_at": None}


def log(msg):
    print(f"{datetime.now(tz=PP).isoformat(timespec='seconds')} {msg}",
          flush=True)


def read_state_for_health():
    # Chart-snapshot visibility first, in its own fail-open path:
    # a missing/corrupt demo_state must not hide it, and a chart
    # read failure must never break /health (watchdog polls it).
    try:
        import ws_events as _ws
        STATUS.update(_ws.WS_STATUS)
    except Exception:
        pass
    try:
        STATUS.update(watcher.chart_health())
    except Exception:
        STATUS.update({"chart_key_present": False,
                       "chart_snapshots_today": 0,
                       "chart_snapshots_cap":
                           watcher.CHART_DAILY_CAP,
                       "chart_last_snapshot_at": None})
    p = data_dir() / "demo_state.json"
    try:
        with open(p) as f:
            s = watcher.normalize_state(json.load(f))
        STATUS["last_bar"] = s.get("last_bar")
        STATUS["strategies"] = {
            tag: {"pending": bool(s["strategies"][tag].get("pending")),
                  "active": bool(watcher.slot_actives(
                      s["strategies"][tag])),
                  "active_count": len(watcher.slot_actives(
                      s["strategies"][tag]))}
            for tag in watcher.STRATEGY_ORDER}
        STATUS["active_count"] = sum(
            v["active_count"] for v in STATUS["strategies"].values())
        # Top-level booleans kept for the watchdog: any strategy.
        STATUS["pending"] = any(v["pending"]
                                for v in STATUS["strategies"].values())
        STATUS["active"] = any(v["active"]
                               for v in STATUS["strategies"].values())
        STATUS["state_version"] = _state_version(data_dir())
        import hashlib as _hl
        STATUS["state_updated_at"] = datetime.fromtimestamp(
            p.stat().st_mtime, tz=PP).isoformat(timespec="seconds")
    except Exception:
        pass


def sync_state():
    """Best-effort state sync for the VM fallback (see sync.py).
    Never fails a watcher run: sync errors are logged, not raised."""
    try:
        snap = write_snapshot(data_dir())
        STATUS["state_version"] = snap.get("version")
        from sync import push_snapshot
        ok, msg = push_snapshot(data_dir())
        log(f"state sync: {msg}")
        return ok
    except Exception as e:
        log(f"state sync failed (non-fatal): {type(e).__name__}")
        return False


def run_check(dry_run=False, force=False):
    """One watcher + trader pass, exactly as the cron did."""
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "7989720061")
    args = ["--chat-id", chat_id]
    if dry_run:
        args.append("--dry-run")
    if force:
        args.append("--force")
    try:
        rc = watcher.main(args)
    except SystemExit as e:
        rc = int(e.code or 0)
    except Exception as e:
        log(f"watcher crashed: {type(e).__name__}: {e}")
        rc = 1
    if rc != 0:
        log(f"watcher exited {rc}")
    targs = ["--config", str(HERE / "config_demo.json"), "--tag", "demo"]
    if dry_run:
        targs += ["--dry-run", "--print-only"]
    try:
        trc = trader.main(targs)
    except SystemExit as e:
        trc = int(e.code or 0)
    except Exception as e:
        log(f"trader crashed: {type(e).__name__}: {e}")
        trc = 1
    if trc != 0:
        log(f"trader exited {trc}")
    STATUS["last_run"] = datetime.now(tz=PP).isoformat(timespec="seconds")
    STATUS["runs"] += 1
    STATUS["error"] = None if (rc == 0 and trc == 0) else f"watcher={rc} trader={trc}"
    if rc == 0 and trc == 0:
        STATUS["last_successful_run"] = STATUS["last_run"]
        sync_state()
    read_state_for_health()
    return rc, trc


def digest_due(now):
    """Tue-Sat 08:00-08:15 Phnom Penh, once per day."""
    if now.weekday() not in (1, 2, 3, 4, 5):  # Tue-Sat
        return False
    if not (8 * 60 <= now.hour * 60 + now.minute < 8 * 60 + 15):
        return False
    return STATUS.get("digest_date") != now.date().isoformat()


def run_digest(dry_run=False):
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "7989720061")
    args = ["--chat-id", chat_id, "--digest"]
    if dry_run:
        args.append("--dry-run")
    rc = watcher.main(args)
    if rc == 0:
        STATUS["digest_date"] = datetime.now(tz=PP).date().isoformat()
    log(f"digest exited {rc}")
    return rc


# ---------------------------------------------------------------------------
# Alive notes + session recaps: heartbeat so a quiet session does not
# look like a dead bot (Naomi: "why so silent", 2026-12-08), plus a
# recap after EVERY session (Naomi approved 2026-12-12, replacing the
# quiet-only end-of-session notes). The loop sends ONE session-start
# note at the first run inside each session, and ONE recap at the
# first run in the recap window after it ends: Prime 00:15-02:00
# after a Mon-Fri evening (Tue-Sat early morning), Asia 16:15-18:00
# Mon-Fri. Only the most recent session is recapped, only inside its
# window -- downtime through the whole window skips that recap, never
# a stale one later. One recap per session date, tracked per
# strategy in $DATA_DIR/alive_notes.json (survives a restart; a
# missing/corrupt file means "not sent"). Best-effort: a failed
# Telegram send is retried on the next loop run inside the window;
# dry-run prints without persisting, so testing never consumes a
# real note. The entry rule, watcher, trader and morning digest are
# untouched. Prime here is the entry prime: Mon-Fri 18:00-24:00,
# plus the Tue-Sat 00:00-00:15 tail (previous evening). Notes and
# recaps are strategy-tagged.
# ---------------------------------------------------------------------------

ALIVE_NOTES_FILE = "alive_notes.json"
PRIME_RECAP_CUTOFF_MINUTES = 120  # Prime recap only before 02:00


def alive_notes_path():
    return data_dir() / ALIVE_NOTES_FILE


def load_alive_notes():
    """Fail-open: a missing or corrupt file means 'nothing sent yet'.
    Current shape: {prime: {date, start_sent, recap_date},
                    asia: {date, start_sent, recap_date}}
    (recap_date = last session date whose recap was sent). The
    pre-recap shape carried quiet_sent instead of recap_date; it is
    preserved here and interpreted at recap time (see
    _legacy_quiet_note_sent), so migration neither resends a quiet
    note already sent nor suppresses a recap that is due. The
    pre-Asia shape {evening, prime_start_sent, quiet_sent} maps to
    Prime, so a redeploy mid-evening does not resend its note."""
    p = alive_notes_path()
    try:
        with open(p) as f:
            d = json.load(f)
        if not isinstance(d, dict):
            return {}
    except (OSError, ValueError):
        return {}
    if "evening" in d and "prime" not in d:
        d = {"prime": {"date": d.get("evening"),
                       "start_sent": bool(d.get("prime_start_sent")),
                       "quiet_sent": bool(d.get("quiet_sent"))}}
    for tag in ("prime", "asia"):
        if not isinstance(d.get(tag), dict):
            d[tag] = {}
    return d


def save_alive_notes(notes):
    p = alive_notes_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    with open(tmp, "w") as f:
        json.dump(notes, f)
    os.replace(tmp, p)


def evening_date_for(dt):
    """The prime-evening date dt belongs to, or None if dt is outside
    prime. The 00:00-00:15 tail belongs to the previous evening."""
    mins = dt.hour * 60 + dt.minute
    wd = dt.weekday()  # Mon=0 .. Sun=6
    if 0 <= wd <= 4 and mins >= 18 * 60:
        return dt.date()
    if 1 <= wd <= 5 and mins <= 15:
        return (dt - timedelta(days=1)).date()
    return None


def is_in_prime(dt):
    return evening_date_for(dt) is not None


def asia_date_for(dt):
    """Today's date if dt is inside the Asia session (Mon-Fri
    07:00-16:00), else None."""
    if dt.weekday() <= 4 and 7 <= dt.hour < 16:
        return dt.date()
    return None


def prime_start_text():
    strat = watcher.BOT_MEMORY.get("strategy", {}) if watcher.BOT_MEMORY else {}
    name = strat.get("name", "v13")
    text = f"🟢 PRIME · 👀 Watching tonight — {name} retest-{watcher.RETEST_WINDOW}"
    brain = watcher.BOT_MEMORY.get("version") if watcher.BOT_MEMORY else None
    if brain:
        text += f" · brain v{brain}"
    return text + " · prime 18:00–24:00"


def asia_start_text():
    strat = watcher.BOT_MEMORY.get("strategy", {}) if watcher.BOT_MEMORY else {}
    name = strat.get("name", "v13")
    text = f"🟡 ASIA · 👀 Watching Asia session — {name} retest-{watcher.RETEST_WINDOW}"
    brain = watcher.BOT_MEMORY.get("version") if watcher.BOT_MEMORY else None
    if brain:
        text += f" · brain v{brain}"
    return text + " · Asia 07:00–16:00"


def count_session_events(tag, start, end):
    """Setups/entries/exits/blocks logged for one strategy in
    [start, end]. Untagged historical events are Prime. Missing or
    corrupt log counts as 0."""
    n = 0
    try:
        for ev in watcher.load_events():
            if ev.get("type") in ("setup", "entry", "exit", "blocked"):
                if str(ev.get("strategy", "prime")) != tag:
                    continue
                t = ev.get("_t")
                if t is not None and start <= t <= end:
                    n += 1
    except Exception:
        return 0
    return n


def count_evening_events(evening):
    """Prime setups/entries/exits/blocks for the evening. Setups can
    form from 15:00 (retest window reaching prime), so the count
    window is [D 15:00, D+1 00:15]."""
    start = datetime(evening.year, evening.month, evening.day, 15, 0,
                     tzinfo=PP)
    end = datetime(evening.year, evening.month, evening.day, 18, 0,
                   tzinfo=PP) + timedelta(hours=6, minutes=15)
    return count_session_events("prime", start, end)


def count_asia_events(day):
    """Asia setups/entries/exits/blocks in [D 04:00, D 16:15]
    (setups can form from 04:00)."""
    start = datetime(day.year, day.month, day.day, 4, 0, tzinfo=PP)
    end = datetime(day.year, day.month, day.day, 16, 15, tzinfo=PP)
    return count_session_events("asia", start, end)


def _bars_processed_window(start, end):
    """M15 bars processed in [start, end], from the state's last_bar.
    None if last_bar is missing, unparseable, or before start."""
    try:
        last = watcher.load_state().get("last_bar")
        if not last:
            return None
        last_dt = watcher.parse_dt(last)
    except Exception:
        return None
    if last_dt < start:
        return None
    capped = min(last_dt, end)
    return int((capped - start).total_seconds() // 900) + 1


def bars_processed(evening):
    """M15 bars processed in the evening window [D 18:00, D+1 00:15]."""
    start = datetime(evening.year, evening.month, evening.day, 18, 0,
                     tzinfo=PP)
    return _bars_processed_window(start, start + timedelta(hours=6,
                                                           minutes=15))


def asia_bars_processed(day):
    """M15 bars processed in the Asia session [D 07:00, D 15:45]."""
    start = datetime(day.year, day.month, day.day, 7, 0, tzinfo=PP)
    end = datetime(day.year, day.month, day.day, 15, 45, tzinfo=PP)
    return _bars_processed_window(start, end)


def _ran_through(moment):
    """True if the watcher processed bars through at least `moment`."""
    try:
        last = watcher.load_state().get("last_bar")
        if not last:
            return False
        return watcher.parse_dt(last) >= moment
    except Exception:
        return False


def bot_ran_through_evening(evening):
    """True if the watcher processed bars through at least 23:45 of
    the evening -- i.e. it was alive at the end of prime, not dead
    mid-evening. Guards the quiet note against a misleading 'ran
    fine' when the bot actually stopped earlier."""
    return _ran_through(datetime(evening.year, evening.month,
                                 evening.day, 23, 45, tzinfo=PP))


def bot_ran_through_asia(day):
    """True if the watcher processed bars through at least 15:45,
    the last Asia-session bar."""
    return _ran_through(datetime(day.year, day.month, day.day,
                                 15, 45, tzinfo=PP))


def _legacy_quiet_note_sent(tag, session_date):
    """Migration check for pre-recap state: the old code set
    quiet_sent both when it SENT a quiet note and when it resolved
    a non-quiet session without sending. Only the first case must
    suppress the new recap, and it is exactly the case where the
    session was quiet (zero setup/entry/exit/block in the old
    count window) and the bot ran through the session end."""
    if tag == "prime":
        return (bot_ran_through_evening(session_date)
                and count_evening_events(session_date) == 0)
    return (bot_ran_through_asia(session_date)
            and count_asia_events(session_date) == 0)


def _session_window(tag, session_date):
    """Recap counting window [start, end) for one session. Prime
    setups form from 15:00, Asia setups from 04:00; the strategy
    tag separates the 15:00-16:00 overlap, so no double counting.
    Exits at/after the window end belong to no recap (the exit
    alert covers them)."""
    base = datetime(session_date.year, session_date.month,
                    session_date.day, tzinfo=PP)
    if tag == "prime":
        return base + timedelta(hours=15), base + timedelta(hours=24)
    return base + timedelta(hours=4), base + timedelta(hours=16)


def _session_events(tag, session_date):
    """This strategy's demo-log events in the recap window.
    Untagged historical events are Prime. Missing/corrupt log
    counts as no events (fail-open)."""
    start, end = _session_window(tag, session_date)
    out = []
    try:
        for ev in watcher.load_events():
            if str(ev.get("strategy", "prime")) != tag:
                continue
            t = ev.get("_t")
            if t is not None and start <= t < end:
                out.append(ev)
    except Exception:
        return []
    return out


def _open_trades(tag, session_date):
    """The strategy's still-open trades from watcher state entered
    in this session's recap window (multi-position: possibly
    several)."""
    try:
        slot = (watcher.load_state().get("strategies", {})
                .get(tag, {}))
        actives = watcher.slot_actives(slot)
    except Exception:
        return []
    start, end = _session_window(tag, session_date)
    out = []
    for active in actives:
        try:
            entered = watcher.parse_dt(active["entry_time"])
        except Exception:
            continue
        if start <= entered < end:
            out.append(active)
    return out


def _open_trade(tag, session_date):
    """First still-open trade in the window, or None (compat)."""
    trades = _open_trades(tag, session_date)
    return trades[0] if trades else None


def session_recap_text(tag, session_date):
    """End-of-session recap for one strategy, in simple words with
    chart-comparable times. Quiet sessions keep the alive proof
    (bars processed); active sessions list counts, each closed
    trade, any trade still open (excluded from net), and the
    session net from exits inside the counting window."""
    label = "🟢 PRIME" if tag == "prime" else "🟡 ASIA"
    header = (f"{label} · Session recap — "
              f"{session_date:%a %b} {session_date.day}")
    events = _session_events(tag, session_date)
    by_type = {}
    for ev in events:
        by_type.setdefault(ev.get("type"), []).append(ev)
    setups = by_type.get("setup", [])
    entries = by_type.get("entry", [])
    exits = by_type.get("exit", [])
    blocked = by_type.get("blocked", [])
    expired = by_type.get("retest_expired", [])
    skipped = by_type.get("stop_too_small", [])
    outside = by_type.get("retest_outside_prime", [])

    if not (setups or entries or exits or blocked):
        if tag == "prime":
            n = bars_processed(session_date)
            ran = bot_ran_through_evening(session_date)
            line = "🌙 No setups tonight"
        else:
            n = asia_bars_processed(session_date)
            ran = bot_ran_through_asia(session_date)
            line = "🌙 No Asia setups today"
        if ran:
            line += " — bot ran fine"
            line += f", processed {n} bars." if n else "."
        elif n:
            line += (f" — processed {n} bars "
                     "(bot did not run through session end).")
        else:
            line += "."
        return f"{header}\n{line}"

    reason_labels = {"usd_bias": "dollar filter",
                     "slot_occupied": "slot occupied",
                     "open_cap": "open cap (3 open)",
                     "daily_cap": "daily cap (3/day)",
                     "daily_loss_cap": "daily loss cap"}
    reason_counts = {}
    for ev in blocked:
        r = reason_labels.get(ev.get("reason"), ev.get("reason")
                              or "blocked")
        reason_counts[r] = reason_counts.get(r, 0) + 1
    counts = (f"Setups: {len(setups)} · Trades: {len(entries)} · "
              f"Blocked: {len(blocked)}")
    if blocked:
        parts = [r if c == 1 else f"{r} ×{c}"
                 for r, c in reason_counts.items()]
        counts += f" ({', '.join(parts)})"
    counts += f" · Expired: {len(expired)}"
    if skipped:
        counts += f" · Skipped (stop too small): {len(skipped)}"
    if outside:
        counts += f" · Touched outside session: {len(outside)}"
    unresolved = (len(setups) - len(entries) - len(blocked)
                  - len(expired) - len(skipped) - len(outside))
    if unresolved > 0:
        counts += f" · Still waiting at session end: {unresolved}"
    lines = [header, counts]

    # "timeout" label kept for historical exits only -- the
    # 20-bar max hold was removed 2026-12-18 (Master B).
    outcome_words = {"target": "target hit", "stop": "stop hit",
                     "breakeven_lock": "locked profit",
                     "timeout": "time up"}
    closed_entry_times = set()
    for ev in exits:
        if ev.get("entry_time"):
            closed_entry_times.add(ev["entry_time"])
        try:
            entry_hhmm = f"{watcher.parse_dt(ev['entry_time']):%H:%M}"
        except Exception:
            entry_hhmm = "?"
        paper_note = ""
        if ev.get("paper_only"):
            early = ev.get("demo_closed_early") or {}
            try:
                at = f"{watcher.parse_dt(early['at']):%H:%M}"
            except Exception:
                at = "earlier"
            reason = str(early.get("reason") or "closed early")
            reason = ("slippage guard" if reason == "slippage_guard"
                      else reason.replace("_", " "))
            paper_note = (f" · 📄 paper-only (demo closed {at}, "
                          f"{reason})")
        lines.append(
            f"• {ev.get('side', '?')} {entry_hhmm} @ "
            f"${ev.get('entry', 0):,.2f} → exit {ev['_t']:%H:%M}, "
            f"{outcome_words.get(ev.get('outcome'), ev.get('outcome'))}, "
            f"{ev.get('net_R', 0):+.2f}R ({ev.get('pnl_usd', 0):+d}$)"
            f"{paper_note}")
    open_trades = _open_trades(tag, session_date)
    open_entry_times = {t.get("entry_time") for t in open_trades}
    after_session = False
    for ev in entries:
        if ev.get("time") in closed_entry_times:
            continue
        if ev.get("time") in open_entry_times:
            continue
        after_session = True
        lines.append(
            f"• {ev.get('side', '?')} {ev['_t']:%H:%M} @ "
            f"${ev.get('entry', 0):,.2f} → result after session end "
            "(see exit alert), not in net")
    for open_trade in open_trades:
        open_entry_time = open_trade.get("entry_time")
        side = "LONG" if open_trade.get("dir") == 1 else "SHORT"
        try:
            entry_hhmm = (f"{watcher.parse_dt(open_entry_time):%H:%M}")
        except Exception:
            entry_hhmm = "?"
        eff_stop = (open_trade.get("be_stop")
                    if open_trade.get("be_armed")
                    and open_trade.get("be_stop")
                    else open_trade.get("stop", 0))
        paper_open = (" · 📄 paper-only (demo closed early)"
                      if watcher.demo_closed_early(
                          open_entry_time, tag) else "")
        lines.append(
            f"• Still open: {side} {entry_hhmm} @ "
            f"${open_trade.get('entry', 0):,.2f} · "
            f"stop ${eff_stop:,.2f} · "
            f"target ${open_trade.get('target', 0):,.2f} "
            f"(not in net){paper_open}")

    net_r = sum(ev.get("net_R", 0) for ev in exits)
    net_usd = sum(ev.get("pnl_usd", 0) for ev in exits)
    if net_r == 0 and net_usd == 0:
        net = "Net: 0.00R ($0)"
    else:
        net = f"Net: {net_r:+.2f}R ({net_usd:+d}$)"
    if not entries and not exits:
        net += " — no trade taken"
    elif open_trades and not exits:
        net += " — trade still open"
    elif after_session and not exits:
        net += " — result after session end"
    lines.append(net)
    return "\n".join(lines)



def _day_trades(session_date):
    """(events, open_trades) for BOTH strategies on this calendar
    day: each strategy's session window (Asia 04:00-16:00, Prime
    15:00-24:00), so the recap chart shows the whole day, not
    only the recapped session (Master B 2026-12-15)."""
    events, open_trades = [], []
    for tag in watcher.STRATEGY_ORDER:
        events.extend(_session_events(tag, session_date))
        open_trades.extend(_open_trades(tag, session_date))
    return events, open_trades


def session_recap_charts(tag, session_date):
    """[(caption, drawings)] for the session-recap reporting
    charts: ALL that day's Asia+Prime closed+open trades as
    position boxes, chunked 3 per photo (free-plan limit) so no
    trade is dropped; one plain chart on a quiet day. Caption
    carries per-strategy counts/net. Fail-open."""
    label = "🟢 PRIME" if tag == "prime" else "🟡 ASIA"
    try:
        events, open_trades = _day_trades(session_date)
        trades = watcher.chart_trades_from_events(
            events, open_trades)
        per_tag = {t: {"trades": 0, "net_r": 0.0, "setups": 0}
                   for t in watcher.STRATEGY_ORDER}
        for ev in events:
            t = str(ev.get("strategy", "prime"))
            if t not in per_tag:
                continue
            if ev.get("type") == "setup":
                per_tag[t]["setups"] += 1
            elif ev.get("type") == "exit":
                per_tag[t]["net_r"] += ev.get("net_R", 0) or 0
        for trade in trades:
            t = str(trade.get("strategy", "prime"))
            if t in per_tag:
                per_tag[t]["trades"] += 1
        net_r = sum(v["net_r"] for v in per_tag.values())
        paper_n = sum(1 for ev in events
                      if ev.get("type") == "exit"
                      and ev.get("paper_only"))
        base = (f"{label} · 📸 RECAP {session_date:%a %b} "
                f"{session_date.day} · "
                f"🟡 ASIA {per_tag['asia']['trades']} trades "
                f"{per_tag['asia']['net_r']:+.2f}R + "
                f"🟢 PRIME {per_tag['prime']['trades']} trades "
                f"{per_tag['prime']['net_r']:+.2f}R · "
                f"day net {net_r:+.2f}R"
                + (f" · 📄 {paper_n} paper-only" if paper_n else ""))
        if not trades:
            return [(base + " · quiet day · OANDA:XAUUSD 15m", [])]
        chunks = watcher.trades_chart_chunks(trades)
        if not chunks:
            return [(base + " · OANDA:XAUUSD 15m", [])]
        out = []
        for i, drawings in enumerate(chunks):
            part = (f" · part {i + 1}/{len(chunks)}"
                    if len(chunks) > 1 else "")
            out.append((base + part + " · OANDA:XAUUSD 15m",
                        drawings))
        return out
    except Exception:
        return [(f"{label} · 📸 RECAP {session_date:%a %b} "
                 f"{session_date.day} · OANDA:XAUUSD 15m", [])]


def session_recap_chart(tag, session_date):
    """First recap chart (compat wrapper)."""
    return session_recap_charts(tag, session_date)[0]


def maybe_alive_notes(now, dry_run=False, send_fn=None,
                      photo_fn=None):
    """Send the session-start notes and end-of-session recaps when
    due, per strategy (Prime evening, Asia daytime), tagged.
    Called once per loop iteration (after run_check). Returns the
    first text sent (or that would be sent in dry-run), else None.
    Never raises: any failure is logged and the daemon keeps
    running. send_fn is a test seam:
    (text, chat_id=..., dry_run=...) -> bool. Dry-run never
    persists, so testing never consumes a real note or recap."""
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "7989720061")
    send = send_fn or send_telegram
    photo = photo_fn or watcher.maybe_chart_photo
    sent_texts = []
    try:
        notes = load_alive_notes()

        def persist():
            if not dry_run:
                save_alive_notes(notes)

        def start_note(tag, session_date, text):
            slot = notes.setdefault(tag, {})
            if slot.get("date") != session_date.isoformat():
                # Preserve the last-recap date across the slot reset:
                # it is the once-per-session recap guard.
                recap_date = slot.get("recap_date")
                slot.clear()
                slot.update({"date": session_date.isoformat(),
                             "start_sent": False})
                if recap_date:
                    slot["recap_date"] = recap_date
                # Not persisted yet: a failed send must leave no
                # trace, so the next run retries from scratch.
            if slot.get("start_sent"):
                return
            ok = send(text, chat_id=chat_id, dry_run=dry_run)
            if dry_run:
                sent_texts.append(text)
                return
            if ok:
                slot["start_sent"] = True
                persist()
                log(f"alive note sent: {text}")
                sent_texts.append(text)
            else:
                log("alive note send failed (will retry next run)")

        def recap_note(tag, session_date):
            slot = notes.setdefault(tag, {})
            if slot.get("recap_date") == session_date.isoformat():
                return
            if (slot.get("date") == session_date.isoformat()
                    and slot.get("quiet_sent")
                    and _legacy_quiet_note_sent(tag, session_date)):
                # Pre-recap code already sent this session's quiet
                # note; record it as recapped, do not resend.
                slot["recap_date"] = session_date.isoformat()
                persist()
                return
            text = session_recap_text(tag, session_date)
            ok = send(text, chat_id=chat_id, dry_run=dry_run)
            if dry_run:
                sent_texts.append(text)
                return
            if ok:
                # Mark on text success first: a photo failure must
                # never block or resend the recap.
                slot["recap_date"] = session_date.isoformat()
                slot.pop("quiet_sent", None)
                persist()
                log(f"session recap sent: {text}")
                sent_texts.append(text)
                try:
                    for caption, drawings in session_recap_charts(
                            tag, session_date):
                        photo(caption, drawings, chat_id, dry_run,
                              now)
                except Exception as e:
                    log("session recap chart failed (non-fatal): "
                        f"{type(e).__name__}")
            else:
                log("session recap send failed (will retry next run)")

        # Asia session start / recap (recap window 16:15-18:00
        # Mon-Fri, before the Prime start note).
        asia_day = asia_date_for(now)
        if asia_day is not None:
            start_note("asia", asia_day, asia_start_text())
        mins = now.hour * 60 + now.minute
        if now.weekday() <= 4 and 16 * 60 + 15 <= mins < 18 * 60:
            recap_note("asia", now.date())

        # Prime evening start / recap (recap window 00:15-02:00
        # Tue-Sat, after a Mon-Fri prime evening; no recap after
        # Sat/Sun evenings, which have no prime session).
        if is_in_prime(now):
            start_note("prime", evening_date_for(now), prime_start_text())
        if 1 <= now.weekday() <= 5 and 15 <= mins < PRIME_RECAP_CUTOFF_MINUTES:
            recap_note("prime", (now - timedelta(days=1)).date())
        return sent_texts[0] if sent_texts else None
    except Exception as e:
        log(f"alive notes failed (non-fatal): {type(e).__name__}: {e}")
        return sent_texts[0] if sent_texts else None


def next_quarter_hour(now):
    """Next M15 boundary after now (Phnom Penh time)."""
    nxt = now.replace(second=0, microsecond=0) + timedelta(minutes=15)
    nxt = nxt.replace(minute=(nxt.minute // 15) * 15)
    if nxt <= now:
        nxt += timedelta(minutes=15)
    return nxt


# Wake this many seconds AFTER each M15 boundary so the just-closed
# bar is final in the API response and processes in the same cycle.
# Waking exactly on the boundary + dropping the latest bar delayed
# every order +15min after bar close (proven 2026-12-15, 0.74R
# slippage incident). Digest/recap/alive windows are minute-wide, so
# +45s still lands inside every window (08:00:45 digest, 00:15:45 /
# 16:15:45 recaps).
LOOP_OFFSET_SECONDS = 45


def next_wake_time(now):
    """Next loop wake: M15 boundary + LOOP_OFFSET_SECONDS."""
    return (next_quarter_hour(now - timedelta(seconds=LOOP_OFFSET_SECONDS))
            + timedelta(seconds=LOOP_OFFSET_SECONDS))


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path in ("/health", "/"):
            read_state_for_health()
            body = json.dumps(STATUS).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *a):
        pass


def serve_health(port):
    srv = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log(f"health endpoint on :{port}/health")
    return srv


def main(argv=None):
    ap = argparse.ArgumentParser(description="XAU demo watcher loop daemon (Homedroid)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args(argv)
    # Homedroid bakes the launch command at deployment creation (proven
    # 2026-12-08: editing the Start command + two redeploys still
    # started dry-run). XAU_FORCE_LIVE=1 forces live mode even when
    # --dry-run is passed, so the mode can be flipped via an env var.
    if os.environ.get("XAU_FORCE_LIVE") == "1":
        args.dry_run = False
    STATUS["mode"] = "dry-run" if args.dry_run else "live"
    # Probe (2026-12-08): Homedroid ignores post-creation config edits,
    # so log whether the env var actually reaches this process.
    log(f"startup: XAU_FORCE_LIVE present={'XAU_FORCE_LIVE' in os.environ}, "
        f"dry_run={args.dry_run}")
    port = int(os.environ.get("PORT", "3000"))
    data_dir().mkdir(parents=True, exist_ok=True)
    serve_health(port)
    log(f"xau-demo-watcher {VERSION} starting (mode={STATUS['mode']}, "
        f"DATA_DIR={data_dir()}, PORT={port})")
    read_state_for_health()
    STATUS["status"] = "ok"

    # Server Events WS instant TP/SL alerts (2026-12-15): daemon
    # thread, live mode only; fail-open, 15-min check is backup.
    ws_listener = None
    if not args.dry_run and not args.once:
        try:
            import ws_events
            ws_listener = ws_events.EventsListener(
                os.environ.get("TELEGRAM_CHAT_ID", "7989720061"),
                status=STATUS)
            ws_listener.start()
            log("ws events listener started (instant TP/SL alerts)")
        except Exception as e:
            log(f"ws listener failed to start (non-fatal): "
                f"{type(e).__name__}: {e}")

    stop = threading.Event()

    def _sig(*_a):
        stop.set()
    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)

    while True:
        now = datetime.now(tz=PP)
        if digest_due(now):
            run_digest(dry_run=args.dry_run)
        run_check(dry_run=args.dry_run, force=args.force)
        maybe_alive_notes(datetime.now(tz=PP), dry_run=args.dry_run)
        if args.once:
            break
        nxt = next_wake_time(datetime.now(tz=PP))
        wait = max((nxt - datetime.now(tz=PP)).total_seconds(), 1)
        log(f"next check at {nxt.isoformat(timespec='seconds')} "
            f"(in {int(wait)}s)")
        if stop.wait(timeout=wait):
            break
    if ws_listener is not None:
        ws_listener.stop.set()
    log("shutting down")
    return 0


if __name__ == "__main__":
    sys.exit(main())
