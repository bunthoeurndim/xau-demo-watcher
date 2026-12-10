#!/usr/bin/env python3
"""Loop daemon: XAU/USD demo watcher + demo trader, Homedroid edition.

Replaces the Muse cron (xau-demo-trader, every 15 min) with a
long-running process on the phone. Every 15 minutes, aligned to M15 bar
closes, it runs one watcher check then one demo-trader check, exactly
as the cron did:
  1. exness_watcher.py -- prime hours 17:45-00:15 Mon-Fri evenings
     (00:00-00:15 Tue-Sat tail closes the 23:45 bar); outside that
     window the watcher skips without spending an API call.
  2. auto_trader.py --config config_demo.json --tag demo -- places a
     DEMO order only when a new demo entry appears (risk gate on).

Plus, Tue-Sat at 08:00 Asia/Phnom_Penh, it runs the watcher digest
(exness_watcher.py --digest) -- the morning demo daily report that the
xau-morning-digest cron used to send.

Health endpoint: GET /health on $PORT (default 3000) returns JSON
{status, last_run, last_successful_run, last_bar, pending, active,
state_version, state_updated_at, digest_date, mode}. The VM fallback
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

VERSION = "1.0.1-homedroid"
STATUS = {"status": "starting", "last_run": None,
          "last_successful_run": None, "last_bar": None,
          "pending": None, "active": None,
          "state_version": None, "state_updated_at": None,
          "digest_date": None,
          "mode": "live", "version": VERSION,
          "error": None, "runs": 0}


def log(msg):
    print(f"{datetime.now(tz=PP).isoformat(timespec='seconds')} {msg}",
          flush=True)


def read_state_for_health():
    p = data_dir() / "demo_state.json"
    try:
        with open(p) as f:
            s = json.load(f)
        STATUS["last_bar"] = s.get("last_bar")
        STATUS["pending"] = bool(s.get("pending"))
        STATUS["active"] = bool(s.get("active"))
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
# Alive notes (2026-12-10): heartbeat so a quiet prime evening does not
# look like a dead bot (Naomi: "why so silent", 2026-12-08). The loop
# sends ONE "Watching tonight" note at the first run inside prime, and
# ONE "No setups tonight" note at the first run after prime ends IF
# the evening was fully quiet (zero setups/entries/exits/USD-bias
# blocks) AND the watcher ran through the end of prime. One per
# evening each, tracked in $DATA_DIR/alive_notes.json (survives a
# restart; a missing/corrupt file means "not sent"). Best-effort: a
# failed Telegram send is retried on the next loop run; dry-run prints
# without persisting, so testing never consumes a real note. The entry
# rule, watcher, trader and morning digest are untouched.
# Prime here is the entry prime: Mon-Fri 18:00-24:00, plus the
# Tue-Sat 00:00-00:15 tail (which belongs to the previous evening).
# The quiet note is only sent in the 00:15-02:00 window after prime
# ends, so a late restart does not send a stale note just before the
# 08:00 digest (which covers the night).
# ---------------------------------------------------------------------------

ALIVE_NOTES_FILE = "alive_notes.json"
QUIET_NOTE_CUTOFF_MINUTES = 120  # only send the quiet note before 02:00


def alive_notes_path():
    return data_dir() / ALIVE_NOTES_FILE


def load_alive_notes():
    """Fail-open: a missing or corrupt file means 'nothing sent yet'."""
    p = alive_notes_path()
    try:
        with open(p) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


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


def prime_start_text():
    strat = watcher.BOT_MEMORY.get("strategy", {}) if watcher.BOT_MEMORY else {}
    name = strat.get("name", "v13")
    text = f"👀 Watching tonight — {name} retest-{watcher.RETEST_WINDOW}"
    brain = watcher.BOT_MEMORY.get("version") if watcher.BOT_MEMORY else None
    if brain:
        text += f" · brain v{brain}"
    return text + " · prime 18:00–24:00"


def count_evening_events(evening):
    """Setups/entries/exits/USD-bias blocks logged in the evening
    window [D 18:00, D+1 00:15]. Missing/corrupt log counts as 0."""
    start = datetime(evening.year, evening.month, evening.day, 18, 0,
                     tzinfo=PP)
    end = start + timedelta(hours=6, minutes=15)
    n = 0
    try:
        for ev in watcher.load_events():
            if ev.get("type") in ("setup", "entry", "exit", "blocked"):
                t = ev.get("_t")
                if t is not None and start <= t <= end:
                    n += 1
    except Exception:
        return 0
    return n


def bars_processed(evening):
    """M15 bars processed in the evening window [D 18:00, D+1 00:15],
    from the state's last_bar. None if last_bar is missing,
    unparseable, or before the evening start."""
    try:
        last = watcher.load_state().get("last_bar")
        if not last:
            return None
        last_dt = watcher.parse_dt(last)
    except Exception:
        return None
    start = datetime(evening.year, evening.month, evening.day, 18, 0,
                     tzinfo=PP)
    end = start + timedelta(hours=6, minutes=15)
    if last_dt < start:
        return None
    capped = min(last_dt, end)
    return int((capped - start).total_seconds() // 900) + 1


def bot_ran_through_evening(evening):
    """True if the watcher processed bars through at least 23:45 of
    the evening -- i.e. it was alive at the end of prime, not dead
    mid-evening. Guards the quiet note against a misleading 'ran
    fine' when the bot actually stopped earlier."""
    try:
        last = watcher.load_state().get("last_bar")
        if not last:
            return False
        last_dt = watcher.parse_dt(last)
    except Exception:
        return False
    return last_dt >= datetime(evening.year, evening.month, evening.day,
                               23, 45, tzinfo=PP)


def maybe_alive_notes(now, dry_run=False, send_fn=None):
    """Send the prime-start / end-of-prime quiet notes when due.
    Called once per loop iteration (after run_check). Returns the text
    sent (or that would be sent in dry-run), else None. Never raises:
    any failure is logged and the daemon keeps running. send_fn is a
    test seam: (text, chat_id=..., dry_run=...) -> bool."""
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "7989720061")
    send = send_fn or send_telegram
    try:
        notes = load_alive_notes()
        if is_in_prime(now):
            ev = evening_date_for(now)
            evs = ev.isoformat()
            if notes.get("evening") != evs:
                notes = {"evening": evs, "prime_start_sent": False,
                         "quiet_sent": False}
            if not notes.get("prime_start_sent"):
                text = prime_start_text()
                ok = send(text, chat_id=chat_id, dry_run=dry_run)
                if dry_run:
                    return text
                if ok:
                    notes["prime_start_sent"] = True
                    save_alive_notes(notes)
                    log(f"alive note sent: {text}")
                    return text
                log("alive note send failed (will retry next run)")
                return None
            return None
        # Outside prime: the evening may just have ended. Only consider
        # the quiet note in the 00:15-02:00 window after prime ends.
        mins = now.hour * 60 + now.minute
        if 15 <= mins < QUIET_NOTE_CUTOFF_MINUTES:
            ev = (now - timedelta(days=1)).date()
            evs = ev.isoformat()
            if notes.get("evening") == evs and not notes.get("quiet_sent"):
                # Resolve the evening (do not re-evaluate) once decided.
                notes["quiet_sent"] = True
                if (bot_ran_through_evening(ev)
                        and count_evening_events(ev) == 0):
                    n = bars_processed(ev)
                    text = ("🌙 No setups tonight — bot ran fine"
                            + (f", processed {n} bars." if n else "."))
                    ok = send(text, chat_id=chat_id, dry_run=dry_run)
                    if dry_run:
                        return text
                    if ok:
                        save_alive_notes(notes)
                        log(f"alive note sent: {text}")
                        return text
                    # Send failed: un-resolve so the next run retries.
                    notes["quiet_sent"] = False
                    log("alive note send failed (will retry next run)")
                    return None
                save_alive_notes(notes)
        return None
    except Exception as e:
        log(f"alive notes failed (non-fatal): {type(e).__name__}: {e}")
        return None


def next_quarter_hour(now):
    """Next M15 boundary after now (Phnom Penh time)."""
    nxt = now.replace(second=0, microsecond=0) + timedelta(minutes=15)
    nxt = nxt.replace(minute=(nxt.minute // 15) * 15)
    if nxt <= now:
        nxt += timedelta(minutes=15)
    return nxt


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
        nxt = next_quarter_hour(datetime.now(tz=PP))
        wait = max((nxt - datetime.now(tz=PP)).total_seconds(), 1)
        log(f"next check at {nxt.isoformat(timespec='seconds')} "
            f"(in {int(wait)}s)")
        if stop.wait(timeout=wait):
            break
    log("shutting down")
    return 0


if __name__ == "__main__":
    sys.exit(main())
