#!/usr/bin/env python3
"""API auto-trader for the XAU/USD M15 retest breakout -- DEMO ONLY.

Ported from the VM auto-trader: logic identical, paths portable.
Reads the demo watcher's state and acts when a NEW demo entry appears.

DEMO ONLY -- HARD GUARD: this package refuses to run unless BOTH the
config account and the credentials account are the demo account
30000281018. The real Cent account must never be used here; its
credentials/config are not in this package at all.

Per new entry:
  1. Snapshot the demo account (balance + open positions). An open
     position means one-position is already taken: skip.
  2. Balance guard: balance must cover the trade's actual risk, and warn
     when balance is under 10x the risk target.
  3. Risk gate (risk_gate/check.py, in-process) on the order, run
     against the paper log with the mirror entry excluded.
  4. Dry-run (default): log the exact order it WOULD place + Telegram
     note. No order is sent. Live (demo) mode only when the config says
     "live" AND the credentials belong to the demo account named in the
     config. --dry-run wins.

Sizing: lots = floor(risk_usd / stop_dist / 100, 2), clamped to the
0.01 minimum. Actual risk is reported, not assumed.

Exits mirror the paper trade: SL/TP close server-side; on a paper
timeout exit the trader closes the demo position via the API (live) or
logs what it would close (dry-run).

Usage:
  auto_trader.py [--config config_demo.json]
                 [--paper-state $DATA_DIR/demo_state.json]
                 [--paper-log $DATA_DIR/demo_paper_trades.jsonl]
                 [--credentials $DATA_DIR/.credentials_demo]
                 [--print-only]   # print Telegram text instead of sending
"""
import argparse
import json
import math
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "risk_gate"))
from exness_client import ExnessClient, data_dir, load_credentials  # noqa: E402
from check import check as gate_check  # noqa: E402
from telegram import send_telegram as _tg_send  # noqa: E402

DEMO_ACCOUNT_ID = "30000281018"
SYMBOL = "XAUUSD"
INSTRUMENT = "XAUUSD"
PRICE_DIGITS = 3
VOLUME_MIN = 0.01
GATE_CONFIG = HERE / "risk_gate" / "gate_config.json"


def fmt_price(x):
    return f"{float(x):.{PRICE_DIGITS}f}"


def floor_lots(risk_usd, stop_dist):
    """Lots rounded DOWN to 2 decimals so risk never exceeds the target.
    Clamped to the 0.01 minimum; returns (lots, actual_risk_usd, clamped)."""
    raw = risk_usd / stop_dist / 100.0
    lots = math.floor(raw * 100) / 100.0
    clamped = False
    if lots < VOLUME_MIN:
        lots = VOLUME_MIN
        clamped = True
    actual = round(lots * 100 * stop_dist, 2)
    return lots, actual, clamped


def send_telegram(text, chat_id, print_only):
    if print_only:
        print(f"[TELEGRAM] {text}")
        return True
    return _tg_send(text, chat_id=chat_id)


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        json.dump(obj, f, indent=2)


def append_log(path, event):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        f.write(json.dumps(event) + "\n")


def filtered_paper_log(paper_log_path, exclude_entry_time):
    """Copy of the paper log without the mirror entry, so the pre-trade
    gate sees the world as it was before this trade was logged."""
    tmp = tempfile.NamedTemporaryFile("w", suffix=".jsonl",
                                      prefix="auto_gate_", delete=False)
    try:
        with open(paper_log_path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if (ev.get("type") == "entry"
                        and str(ev.get("time")) == str(exclude_entry_time)):
                    continue
                tmp.write(line + "\n")
    except FileNotFoundError:
        pass
    tmp.close()
    return tmp.name


def latest_exit_for(paper_log_path, entry_time):
    """Most recent exit event for a given entry_time, or None."""
    found = None
    try:
        with open(paper_log_path) as f:
            for line in f:
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if (ev.get("type") == "exit"
                        and str(ev.get("entry_time")) == str(entry_time)):
                    found = ev
    except FileNotFoundError:
        pass
    return found


def default_creds_path():
    env = os.environ.get("EXNESS_CREDENTIALS_FILE", "").strip()
    if env:
        return Path(os.path.expanduser(env))
    in_data = data_dir() / ".credentials_demo"
    if in_data.exists():
        return in_data
    for cand in (
        Path("/mnt/homedroid/.xau-demo-watcher/.credentials_demo"),
        Path("/data/data/dev.homedroid/files/home/.xau-demo-watcher/.credentials_demo"),
    ):
        if cand.exists():
            return cand
    return HERE / ".credentials_demo"


def main(argv=None):
    ap = argparse.ArgumentParser(description="Exness API auto-trader, DEMO ONLY (dry-run by default)")
    ap.add_argument("--config", default=str(HERE / "config_demo.json"))
    ap.add_argument("--paper-state", default=None,
                    help="default: $DATA_DIR/demo_state.json")
    ap.add_argument("--paper-log", default=None,
                    help="default: $DATA_DIR/demo_paper_trades.jsonl")
    ap.add_argument("--credentials", default=None,
                    help="credentials file (default: $EXNESS_CREDENTIALS_FILE or $DATA_DIR/.credentials_demo)")
    ap.add_argument("--tag", default="demo",
                    help="suffix for this run's state/log files (default: demo)")
    ap.add_argument("--dry-run", action="store_true",
                    help="force dry-run even if the config says live (testing)")
    ap.add_argument("--print-only", action="store_true",
                    help="print Telegram text instead of sending it")
    args = ap.parse_args(argv)

    ddir = data_dir()
    paper_state = Path(args.paper_state) if args.paper_state else ddir / "demo_state.json"
    paper_log = Path(args.paper_log) if args.paper_log else ddir / "demo_paper_trades.jsonl"
    tag_suffix = f"_{args.tag}" if args.tag else ""
    log_path = ddir / f"auto_trades{tag_suffix}.jsonl"
    state_path = ddir / f"trader_state{tag_suffix}.json"
    now = datetime.now().astimezone().isoformat(timespec="seconds")

    if (HERE / "DISABLED").exists():
        print("auto-trader DISABLED (DISABLED file present), doing nothing")
        return 0
    cfg = load_json(args.config, {})
    risk_usd = float(cfg.get("risk_usd", 100))
    chat_id = str(cfg.get("chat_id", os.environ.get("TELEGRAM_CHAT_ID", "7989720061")))
    warn_multiple = float(cfg.get("warn_balance_multiple", 10))
    currency = str(cfg.get("currency", "USD")).upper()
    gate_cfg = load_json(GATE_CONFIG, {})

    # DEMO-ONLY hard guard: refuse anything that is not the demo account.
    if str(cfg.get("account_id")) != DEMO_ACCOUNT_ID:
        print(f"REFUSING: config account {cfg.get('account_id')} is not "
              f"the demo account {DEMO_ACCOUNT_ID}", file=sys.stderr)
        return 1
    creds_path = Path(args.credentials) if args.credentials else default_creds_path()
    client = ExnessClient(creds=load_credentials(creds_path))
    if str(client.account_id) != DEMO_ACCOUNT_ID:
        print(f"REFUSING: credentials account {client.account_id} is not "
              f"the demo account {DEMO_ACCOUNT_ID}", file=sys.stderr)
        return 1
    if currency != "USD":
        print(f"REFUSING: demo config currency is {currency}, expected USD",
              file=sys.stderr)
        return 1

    # Live mode (demo orders, fake money): config "mode": "live" only
    # when the credentials belong to the account the config names.
    # --dry-run wins. There is no LIVE-file fallback in this package.
    live = False
    if cfg.get("mode") == "live" and not args.dry_run:
        if str(client.account_id) != str(cfg.get("account_id")):
            print(f"REFUSING live mode: config account {cfg.get('account_id')} "
                  f"!= credentials account {client.account_id}", file=sys.stderr)
            return 1
        live = True
    mode = "live" if live else "dry-run"

    tstate = load_json(state_path, {"last_entry_time": None, "open_position": None})
    paper = load_json(paper_state, {"last_bar": None, "pending": None, "active": None})
    active = paper.get("active")

    def log(event):
        event["at"] = now
        event["mode"] = mode
        append_log(log_path, event)
        print(json.dumps(event))

    # --- exits: the paper trade closed; reconcile any real position. ---
    open_pos = tstate.get("open_position")
    if open_pos and not active:
        ex = latest_exit_for(paper_log, open_pos.get("entry_time"))
        outcome = (ex or {}).get("outcome", "unknown")
        if live:
            status, snap = client.get_snapshot()
            still_open = []
            if status == 200:
                still_open = [p for p in snap.get("positions", [])
                              if str(p.get("position_id")) == str(open_pos.get("position_id"))]
            if still_open:
                s2, ack = client.close_position(open_pos["position_id"],
                                                idempotency_key=open_pos.get("close_key") or None)
                log({"action": "close", "position_id": open_pos.get("position_id"),
                     "outcome": outcome, "close_status": s2, "ack": ack})
                send_telegram(
                    f"🔒 AUTO closed {open_pos['side']} (paper exit: {outcome}).", chat_id, args.print_only)
            else:
                log({"action": "already_closed", "position_id": open_pos.get("position_id"),
                     "outcome": outcome})
        else:
            log({"action": "would_close" if outcome == "timeout" else "exit_observed",
                 "position_id": open_pos.get("position_id"), "outcome": outcome,
                 "note": "dry-run: no real position exists"})
            if outcome == "timeout":
                send_telegram(
                    f"🤖 DRY-RUN would close position (paper timeout exit, 20 bars). "
                    f"No real position exists.", chat_id, args.print_only)
        tstate["open_position"] = None
        save_json(state_path, tstate)

    # --- entries: a new paper trade appeared. ---
    if active and str(active.get("entry_time")) != str(tstate.get("last_entry_time")):
        entry_time = str(active["entry_time"])
        direction = int(active["dir"])
        side = "LONG" if direction == 1 else "SHORT"
        api_side = "buy" if direction == 1 else "sell"
        entry = float(active["entry"])
        stop = float(active["stop"])
        target = float(active["target"])
        stop_dist = abs(entry - stop)
        lots, actual_risk, clamped = floor_lots(risk_usd, stop_dist)
        order = {"symbol": SYMBOL, "side": api_side, "volume": lots,
                 "entry": entry, "stop": stop, "target": target,
                 "time": entry_time}

        # 1. Snapshot: demo positions + balance. Transient failure -> retry later.
        try:
            status, snap = client.get_snapshot()
        except (FileNotFoundError, PermissionError, ValueError, RuntimeError) as e:
            print(f"snapshot unavailable, retry later: {e}", file=sys.stderr)
            return 1
        if status != 200:
            print(f"snapshot failed ({status}): {snap}, retry later", file=sys.stderr)
            return 1
        positions = snap.get("positions", []) or []
        raw_balance = float(snap.get("account_state", {}).get("balance", 0))
        balance_usd = raw_balance  # demo account is USD, not USC

        if positions:
            log({"action": "skipped", "reason": "real_position_open",
                 "entry_time": entry_time, "side": side,
                 "real_positions": len(positions)})
            send_telegram(
                f"⛔ AUTO skipped {side} entry: a real position is already open. "
                f"Check the account before trading again.", chat_id, args.print_only)
            tstate["last_entry_time"] = entry_time
            save_json(state_path, tstate)
            return 0

        # 2. Balance guard.
        if balance_usd < actual_risk:
            log({"action": "blocked", "reason": "balance_too_low",
                 "entry_time": entry_time, "side": side, "lots": lots,
                 "actual_risk_usd": actual_risk, "balance_usd": balance_usd})
            send_telegram(
                f"⛔ AUTO order BLOCKED — {side} {lots} lots: balance ${balance_usd:,.2f} "
                f"is under the ${actual_risk:,.2f} risk. No order sent.",
                chat_id, args.print_only)
            tstate["last_entry_time"] = entry_time
            save_json(state_path, tstate)
            return 0
        balance_warn = balance_usd < warn_multiple * risk_usd

        # 3. Risk gate (mirror entry excluded from the paper log).
        filtered = filtered_paper_log(paper_log, entry_time)
        try:
            res = gate_check([order], gate_cfg, paper_log=filtered,
                             today=entry_time[:10])
        finally:
            Path(filtered).unlink(missing_ok=True)
        verdict = res["results"][0]["verdict"] if res["results"] else "BLOCK"
        reasons = res["results"][0]["reasons"] if res["results"] else ["no verdict"]
        if verdict != "PASS":
            log({"action": "blocked", "reason": "risk_gate", "entry_time": entry_time,
                 "side": side, "lots": lots, "actual_risk_usd": actual_risk,
                 "gate_reasons": reasons})
            send_telegram(
                f"⛔ AUTO order BLOCKED — {side} {lots} lots @ ${entry:,.2f}: "
                + "; ".join(reasons) + ". No order sent.",
                chat_id, args.print_only)
            tstate["last_entry_time"] = entry_time
            save_json(state_path, tstate)
            return 0

        # 4. Gate passed: place (live demo) or would-place (dry-run).
        clamped_note = (f" (clamped to minimum 0.01 lots; target risk was ${risk_usd:,.0f})"
                        if clamped else "")
        warn_note = (f" Balance ${balance_usd:,.2f} is under {warn_multiple:.0f}x the "
                     f"${risk_usd:,.0f} risk target." if balance_warn else "")
        if not live:
            log({"action": "would_place", "entry_time": entry_time, "side": side,
                 "instrument": INSTRUMENT, "lots": lots, "entry": entry,
                 "stop": stop, "target": target, "actual_risk_usd": actual_risk,
                 "target_risk_usd": risk_usd, "clamped_min_size": clamped,
                 "balance_usd": balance_usd, "gate": "PASS"})
            send_telegram(
                f"🤖 DRY-RUN would place {side} {lots} lots XAUUSD @ ~${entry:,.2f} (market) — "
                f"SL ${stop:,.2f}, TP ${target:,.2f}. Risk ${actual_risk:,.2f} "
                f"(target ${risk_usd:,.0f}). Gate PASS. Balance ${balance_usd:,.2f}."
                + clamped_note + warn_note,
                chat_id, args.print_only)
            tstate["last_entry_time"] = entry_time
            save_json(state_path, tstate)
            return 0

        # Live path (demo account only -- guarded above).
        idem = f"auto-{entry_time}-{api_side}"
        tstate["pending_idempotency"] = idem
        save_json(state_path, tstate)
        status, ack = client.open_position(
            INSTRUMENT, api_side, f"{lots:.2f}",
            stop_loss_price=fmt_price(stop), take_profit_price=fmt_price(target),
            comment=f"auto {side} {entry_time}", idempotency_key=idem)
        log({"action": "placed", "entry_time": entry_time, "side": side,
             "lots": lots, "entry": entry, "stop": stop, "target": target,
             "actual_risk_usd": actual_risk, "open_status": status, "ack": ack})
        if status == 202:
            pre_ids = {str(p.get("position_id")) for p in positions}
            try:
                s2, snap2 = client.get_snapshot()
                new_pos = [p for p in (snap2.get("positions", []) or [])
                           if str(p.get("position_id")) not in pre_ids]
            except Exception:
                new_pos = []
            if new_pos:
                tstate["open_position"] = {
                    "position_id": str(new_pos[0].get("position_id")),
                    "entry_time": entry_time, "side": side,
                    "close_key": f"close-{entry_time}-{api_side}"}
            send_telegram(
                f"✅ AUTO {side} {lots} lots placed (operation {ack.get('operation_id')}). "
                f"SL ${stop:,.2f}, TP ${target:,.2f}, risk ${actual_risk:,.2f}.",
                chat_id, args.print_only)
        else:
            send_telegram(
                f"⚠️ AUTO {side} {lots} lots NOT accepted ({status}): {ack}. No fill.",
                chat_id, args.print_only)
        tstate["last_entry_time"] = entry_time
        save_json(state_path, tstate)
        return 0

    print("no new paper entry to act on")
    return 0


if __name__ == "__main__":
    sys.exit(main())
