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
