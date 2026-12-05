#!/usr/bin/env python3
"""VM fallback watchdog (lightweight, no LLM, no token burn).

Polls the phone daemon's /health endpoint and decides whether the
phone is stale. It does NOT run a Muse agent per poll: this script is
meant to be run by a small system hook / shell cron every 5 minutes
(see README, "Fallback"), and it only does real work when the phone
is stale.

Stale (during prime hours Mon-Fri 17:45-00:15, plus Sat 00:00-00:15
tail): no successful run in >30 minutes, i.e. health's
last_successful_run is older than 30 min, or the endpoint is
unreachable for 2 consecutive polls. Outside prime hours the phone
is allowed to be idle -- a stale reading then is NOT a failure.

Fallback (only with --fallback, and only at a quarter-hour bar
boundary): pull the latest state snapshot (sync.py, data repo),
then run one watcher+trader pass locally (main.py --once) with the
restored state, and send a Telegram alert that the VM has taken
over. Hand-back: when /health is fresh for 2 consecutive polls AND
the phone's state_version is >= the VM's, stop running fallback
passes; the phone resumes as primary. Only one side is ever active:
the watchdog keeps a lock file (watchdog_state.json in $DATA_DIR)
recording who is primary, and a side only takes over after pulling
the other side's latest state.

Exit codes (for --check-once): 0 = phone healthy or outside prime,
1 = phone stale (fallback needed), 2 = health unreachable.
"""
import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

try:
    from zoneinfo import ZoneInfo
    PP = ZoneInfo("Asia/Phnom_Penh")
except Exception:
    PP = timezone(timedelta(hours=7))

STALE_MINUTES = 30
CONSECUTIVE_FAILURES_TO_TRIGGER = 2


def is_prime(now):
    """Prime window, same as the watcher: Mon-Fri 17:45-00:15, with the
    Sat 00:00-00:15 tail. now is Phnom Penh aware."""
    minutes = now.hour * 60 + now.minute
    in_window = (17 * 60 + 45) <= minutes or minutes <= 15
    weekday = now.weekday()
    if minutes <= 15 and weekday == 0:
        in_window = False
    if weekday == 6:
        in_window = False
    return in_window


def fetch_health(url, timeout=10):
    """Returns (health_dict_or_None, error_or_None)."""
    # Cloudflare's bot check returns 403 to bare urllib (no UA), so
    # send a plain browser-like User-Agent like curl does.
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36",
        "Accept": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode() or "{}"), None
    except Exception as e:
        return None, f"{type(e).__name__}"


def parse_health_time(raw):
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).strip())
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=PP)
    return dt.astimezone(PP)


def is_stale(health, now, consecutive_failures=0):
    """True when the phone has not had a successful run in >30 min
    during prime hours. Returns (stale, reason). Outside prime hours
    the phone is allowed to be idle."""
    if not is_prime(now):
        return False, "outside prime hours"
    if health is None:
        if consecutive_failures >= CONSECUTIVE_FAILURES_TO_TRIGGER:
            return True, f"health unreachable ({consecutive_failures} polls)"
        return False, "health unreachable (first failure, waiting)"
    last = parse_health_time(
        health.get("last_successful_run") or health.get("last_run"))
    if last is None:
        return True, "health has no successful run timestamp"
    age_min = (now - last).total_seconds() / 60.0
    if age_min > STALE_MINUTES:
        return True, f"last successful run {age_min:.0f} min ago"
    return False, f"healthy ({age_min:.0f} min since last run)"


def watchdog_state_path(data_dir):
    return Path(data_dir) / "watchdog_state.json"


def load_watchdog_state(data_dir):
    p = watchdog_state_path(data_dir)
    try:
        with open(p) as f:
            return json.load(f)
    except Exception:
        return {"primary": "phone", "failures": 0,
                "healthy_polls": 0, "last_transition": None}


def save_watchdog_state(data_dir, state):
    p = watchdog_state_path(data_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w") as f:
        json.dump(state, f, indent=2)


def decide(health, now, wd_state):
    """Pure decision: returns (action, reason) where action is one of
    'ok', 'wait', 'takeover', 'handback', 'fallback_running'."""
    stale, reason = is_stale(health, now, wd_state.get("failures", 0))
    primary = wd_state.get("primary", "phone")
    if primary == "phone":
        if stale:
            return "takeover", reason
        return "ok", reason
    # VM is primary (fallback active).
    if health is not None:
        phone_ver = health.get("state_version")
        vm_ver = wd_state.get("vm_state_version")
        fresh, _ = is_stale(health, now, 0)
        if not fresh and (phone_ver is None or vm_ver is None
                          or phone_ver >= vm_ver):
            if wd_state.get("healthy_polls", 0) + 1 >= 2:
                return "handback", "phone healthy for 2 polls"
            return "fallback_running", "phone recovering (1 healthy poll)"
    return "fallback_running", reason


def run_fallback_once(dry_run=False):
    """Pull latest state, then run one check locally. Returns exit code."""
    from sync import pull_snapshot
    ok, msg = pull_snapshot(os.environ.get("DATA_DIR", ""))
    print(f"state pull: {msg}")
    env = dict(os.environ)
    env["PORT"] = os.environ.get("FALLBACK_PORT", "3001")
    cmd = [sys.executable, str(HERE / "main.py"), "--once"]
    if dry_run:
        cmd.append("--dry-run")
    r = subprocess.run(cmd, env=env)
    return r.returncode


def main(argv=None):
    ap = argparse.ArgumentParser(description="VM fallback watchdog (no LLM)")
    ap.add_argument("--health-url", default=os.environ.get(
        "HEALTH_URL", "http://localhost:3000/health"))
    ap.add_argument("--data-dir", default=os.environ.get("DATA_DIR", ""))
    ap.add_argument("--check-once", action="store_true")
    ap.add_argument("--fallback", action="store_true",
                    help="actually run the fallback pass when stale")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    data_dir = args.data_dir or str(Path.home() / ".xau-demo-watcher")
    now = datetime.now(tz=PP)
    health, err = fetch_health(args.health_url)
    wd = load_watchdog_state(data_dir)
    if health is None:
        wd["failures"] = wd.get("failures", 0) + 1
    else:
        wd["failures"] = 0
    action, reason = decide(health, now, wd)
    print(f"{now.isoformat(timespec='seconds')} phone={action} ({reason})"
          + (f" health_error={err}" if err else ""))
    if action == "takeover":
        wd["primary"] = "vm"
        wd["last_transition"] = now.isoformat()
        wd["healthy_polls"] = 0
        save_watchdog_state(data_dir, wd)
        print("TELEGRAM: phone watcher stale -- VM fallback taking over")
        if args.fallback:
            # Handover only at a bar boundary: wait for the next
            # quarter-hour if we are not on one.
            if now.minute % 15 != 0 or now.second > 5:
                nxt = now.replace(second=0, microsecond=0)
                nxt += timedelta(minutes=15 - (now.minute % 15))
                print(f"waiting until bar boundary {nxt.isoformat(timespec='seconds')}")
                import time as _t
                _t.sleep(max((nxt - datetime.now(tz=PP)).total_seconds(), 0))
            rc = run_fallback_once(dry_run=args.dry_run)
            return 1 if rc != 0 else 1  # still stale until phone recovers
        return 1
    if action == "handback":
        wd["primary"] = "phone"
        wd["healthy_polls"] = 0
        wd["last_transition"] = now.isoformat()
        save_watchdog_state(data_dir, wd)
        print("TELEGRAM: phone watcher healthy again -- handing back to phone")
        return 0
    if action == "fallback_running":
        wd["healthy_polls"] = (wd.get("healthy_polls", 0) + 1
                               if health is not None else 0)
        save_watchdog_state(data_dir, wd)
        if args.fallback:
            return run_fallback_once(dry_run=args.dry_run)
        return 1
    save_watchdog_state(data_dir, wd)
    return 0


if __name__ == "__main__":
    sys.exit(main())
