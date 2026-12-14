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
logs what it would close (dry-run). Asia breakeven+lock (2026-12-14
experiment): when the paper trade arms the lock, the trader moves the
demo stop to the lock price server-side by PATCH-ing the attached
"sltp" order (verified on demo 2026-12-14; both SL+TP sent, TP
preserved), verifies via snapshot, and logs be_stop_moved /
be_stop_move_failed. On any failure the fallback stays: the demo
position keeps its stop and is closed via the API when the paper
breakeven_lock exit fires (existing reconciliation: paper owner gone
+ demo position still open -> close; already-closed server-side is a
no-op). Prime positions are never modified.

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
from exness_client import (  # noqa: E402
    ExnessClient, data_dir, find_sltp_order, load_credentials)
from check import check as gate_check  # noqa: E402
from telegram import send_telegram as _tg_send  # noqa: E402

DEMO_ACCOUNT_ID = "30000281018"
SYMBOL = "XAUUSD"
INSTRUMENT = "XAUUSD"
PRICE_DIGITS = 3
VOLUME_MIN = 0.01
GATE_CONFIG = HERE / "risk_gate" / "gate_config.json"
# Parallel strategies (2026-12-11): Prime (evening) + Asia (daytime),
# same rule, separate tracking, one shared position slot, combined
# daily caps (enforced by the risk gate over the shared paper log).
STRATEGY_PREFIX = {"prime": "🟢 PRIME · ", "asia": "🟡 ASIA · "}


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


def filtered_paper_log(paper_log_path, exclude_entry_time,
                       exclude_strategy="prime"):
    """Copy of the paper log without the mirror entry, so the pre-trade
    gate sees the world as it was before this trade was logged. The
    mirror is matched by entry time AND strategy (untagged historical
    entries are Prime); the other strategy's entries stay in, so the
    gate's daily caps count both strategies combined."""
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
                        and str(ev.get("time")) == str(exclude_entry_time)
                        and str(ev.get("strategy", "prime")) == exclude_strategy):
                    continue
                tmp.write(line + "\n")
    except FileNotFoundError:
        pass
    tmp.close()
    return tmp.name


def latest_exit_for(paper_log_path, entry_time, strategy="prime"):
    """Most recent exit event for a given entry_time + strategy
    (untagged historical exits are Prime), or None."""
    found = None
    try:
        with open(paper_log_path) as f:
            for line in f:
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if (ev.get("type") == "exit"
                        and str(ev.get("entry_time")) == str(entry_time)
                        and str(ev.get("strategy", "prime")) == strategy):
                    found = ev
    except FileNotFoundError:
        pass
    return found


def paper_actives(paper):
    """{strategy: active-or-None} from watcher state, accepting both
    the current strategies shape and the old {pending, active} shape
    (old active is Prime)."""
    strategies = paper.get("strategies") if isinstance(paper, dict) else None
    if isinstance(strategies, dict):
        out = {}
        for tag in ("prime", "asia"):
            slot = strategies.get(tag)
            out[tag] = slot.get("active") if isinstance(slot, dict) else None
        return out
    return {"prime": paper.get("active") if isinstance(paper, dict) else None,
            "asia": None}


def handle_be_stop_move(client, open_pos, owner_active, live, log, notify):
    """Asia breakeven+lock: move the demo stop to the lock price.

    Fires when the Asia paper trade that owns the demo position has
    armed the lock (be_armed/be_stop in watcher state -- restart-safe
    and equivalent to the be_armed event) and the stop has not yet
    been moved to that price. Prime positions are never modified.
    Live: PATCH the attached sltp order (TP preserved from snapshot),
    then verify the new stop in a fresh snapshot. Any failure keeps
    the existing fallback (API close on the paper breakeven_lock
    exit) and is retried next cycle with the same deterministic
    idempotency key; the failure Telegram note is sent once per
    position. Dry-run logs would_modify_stop, no API write.
    Returns True when open_pos flags changed (caller saves state)."""
    if not open_pos or not owner_active:
        return False
    if str(open_pos.get("strategy", "prime")) != "asia":
        return False  # Prime is never modified
    if not owner_active.get("be_armed") or owner_active.get("be_stop") is None:
        return False
    lock = float(owner_active["be_stop"])
    moved_to = open_pos.get("be_stop_moved_to")
    if moved_to is not None and abs(float(moved_to) - lock) <= 0.001:
        return False  # already moved (idempotent across cycles/restarts)
    prefix = STRATEGY_PREFIX["asia"]
    entry_time = open_pos.get("entry_time")
    if not live:
        log({"action": "would_modify_stop", "strategy": "asia",
             "position_id": open_pos.get("position_id"),
             "entry_time": entry_time, "be_stop": lock,
             "note": "dry-run: no real position exists"})
        notify(f"{prefix}🤖 DRY-RUN would move demo stop to ${lock:,.2f} "
               f"(breakeven+lock). No real position exists.")
        open_pos["be_stop_moved_to"] = lock
        return True
    try:
        res = client.modify_stop_loss(
            open_pos["position_id"], lock, take_profit_price=None,
            idempotency_key=f"be-lock-{entry_time}")
    except Exception as e:  # transport/discovery fault: fallback stays
        res = {"ok": False, "error": f"exception: {e}"}
    verified = False
    if res.get("ok"):
        # Server-side truth, not just the 202 ACK.
        try:
            status, snap = client.get_snapshot()
            sltp = find_sltp_order(snap, open_pos["position_id"]) \
                if status == 200 else None
            verified = bool(
                sltp and abs(float(sltp["stop_loss_price"]) - lock) <= 0.001)
        except Exception:
            verified = False
    if res.get("ok") and verified:
        log({"action": "be_stop_moved", "strategy": "asia",
             "position_id": open_pos.get("position_id"),
             "entry_time": entry_time, "be_stop": lock,
             "old_stop": res.get("old_stop"),
             "take_profit_price": res.get("take_profit_price"),
             "already": bool(res.get("already")),
             "order_id": res.get("order_id")})
        notify(f"{prefix}🔒 Demo stop moved to ${lock:,.2f} "
               f"(breakeven+lock). Target unchanged.")
        open_pos["be_stop_moved_to"] = lock
        return True
    reason = res.get("error") or "verify_mismatch"
    log({"action": "be_stop_move_failed", "strategy": "asia",
         "position_id": open_pos.get("position_id"),
         "entry_time": entry_time, "be_stop": lock, "reason": reason,
         "status": res.get("status"), "ack": res.get("ack"),
         "note": "fallback: API close on paper breakeven_lock exit"})
    if not open_pos.get("be_stop_move_notified"):
        notify(f"{prefix}⚠️ Could not move demo stop to ${lock:,.2f} "
               f"({reason}). Paper lock still applies; demo position "
               f"will be closed by API if the lock exit fires.")
        open_pos["be_stop_move_notified"] = True
        return True
    return False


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
    actives = paper_actives(paper)
    # Shared one-position slot: at most one strategy should be active.
    # If both somehow are (corrupt/manual state), Prime wins and the
    # anomaly is logged; the other entry is not traded.
    active_tag = next((tag for tag in ("prime", "asia") if actives[tag]), None)
    active = actives[active_tag] if active_tag else None
    if actives["prime"] and actives["asia"]:
        print("WARNING: both strategies active in paper state; "
              "trading Prime only", file=sys.stderr)

    def log(event):
        event["at"] = now
        event["mode"] = mode
        append_log(log_path, event)
        print(json.dumps(event))

    # --- exits: the paper trade closed; reconcile any real position. ---
    # The open position records its owner strategy; it reconciles when
    # THAT strategy's paper trade is gone (matched by entry_time +
    # strategy), even if the other strategy has since entered.
    open_pos = tstate.get("open_position")
    if open_pos:
        owner = str(open_pos.get("strategy", "prime"))
        owner_active = actives.get(owner)
        owner_still_open = bool(
            owner_active
            and str(owner_active.get("entry_time")) == str(open_pos.get("entry_time")))
    else:
        owner, owner_still_open = "prime", False
    if open_pos and not owner_still_open:
        ex = latest_exit_for(paper_log, open_pos.get("entry_time"), owner)
        outcome = (ex or {}).get("outcome", "unknown")
        prefix = STRATEGY_PREFIX.get(owner, "")
        if live:
            status, snap = client.get_snapshot()
            still_open = []
            if status == 200:
                still_open = [p for p in snap.get("positions", [])
                              if str(p.get("position_id")) == str(open_pos.get("position_id"))]
            if still_open:
                s2, ack = client.close_position(open_pos["position_id"],
                                                idempotency_key=open_pos.get("close_key") or None)
                log({"action": "close", "strategy": owner,
                     "position_id": open_pos.get("position_id"),
                     "outcome": outcome, "close_status": s2, "ack": ack})
                send_telegram(
                    f"{prefix}🔒 AUTO closed {open_pos['side']} (paper exit: {outcome}).", chat_id, args.print_only)
            else:
                log({"action": "already_closed", "strategy": owner,
                     "position_id": open_pos.get("position_id"),
                     "outcome": outcome})
        else:
            # Timeout and Asia breakeven_lock exits have no server-side
            # close at the paper price, so live mode closes via API;
            # dry-run logs the same would-close.
            api_close = outcome in ("timeout", "breakeven_lock")
            log({"action": "would_close" if api_close else "exit_observed",
                 "strategy": owner,
                 "position_id": open_pos.get("position_id"), "outcome": outcome,
                 "note": "dry-run: no real position exists"})
            if api_close:
                send_telegram(
                    f"{prefix}🤖 DRY-RUN would close position (paper {outcome} exit). "
                    f"No real position exists.", chat_id, args.print_only)
        tstate["open_position"] = None
        save_json(state_path, tstate)

    # --- Asia breakeven+lock: move demo stop to the lock price. ---
    if open_pos and owner_still_open:
        if handle_be_stop_move(
                client, open_pos, actives.get(owner), live, log,
                lambda text: send_telegram(text, chat_id, args.print_only)):
            save_json(state_path, tstate)

    # --- entries: a new paper trade appeared. ---
    # Seen-entries are keyed by (strategy, entry_time); a pre-Asia
    # trader state has no last_entry_strategy and means Prime.
    seen = (str(tstate.get("last_entry_strategy", "prime")),
            str(tstate.get("last_entry_time")))
    if active and (active_tag, str(active.get("entry_time"))) != seen:
        strategy = active_tag
        prefix = STRATEGY_PREFIX.get(strategy, "")
        entry_time = str(active["entry_time"])

        def mark_seen():
            tstate["last_entry_time"] = entry_time
            tstate["last_entry_strategy"] = strategy
            save_json(state_path, tstate)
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
                 "time": entry_time, "strategy": strategy}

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
            log({"strategy": strategy, "action": "skipped", "reason": "real_position_open",
                 "entry_time": entry_time, "side": side,
                 "real_positions": len(positions)})
            send_telegram(
                f"{prefix}⛔ AUTO skipped {side} entry: a real position is already open. "
                f"Check the account before trading again.", chat_id, args.print_only)
            mark_seen()
            return 0

        # 2. Balance guard.
        if balance_usd < actual_risk:
            log({"strategy": strategy, "action": "blocked", "reason": "balance_too_low",
                 "entry_time": entry_time, "side": side, "lots": lots,
                 "actual_risk_usd": actual_risk, "balance_usd": balance_usd})
            send_telegram(
                f"{prefix}⛔ AUTO order BLOCKED — {side} {lots} lots: balance ${balance_usd:,.2f} "
                f"is under the ${actual_risk:,.2f} risk. No order sent.",
                chat_id, args.print_only)
            mark_seen()
            return 0
        balance_warn = balance_usd < warn_multiple * risk_usd

        # 3. Risk gate (mirror entry excluded from the paper log).
        filtered = filtered_paper_log(paper_log, entry_time, strategy)
        try:
            res = gate_check([order], gate_cfg, paper_log=filtered,
                             today=entry_time[:10])
        finally:
            Path(filtered).unlink(missing_ok=True)
        verdict = res["results"][0]["verdict"] if res["results"] else "BLOCK"
        reasons = res["results"][0]["reasons"] if res["results"] else ["no verdict"]
        if verdict != "PASS":
            log({"strategy": strategy, "action": "blocked", "reason": "risk_gate", "entry_time": entry_time,
                 "side": side, "lots": lots, "actual_risk_usd": actual_risk,
                 "gate_reasons": reasons})
            send_telegram(
                f"{prefix}⛔ AUTO order BLOCKED — {side} {lots} lots @ ${entry:,.2f}: "
                + "; ".join(reasons) + ". No order sent.",
                chat_id, args.print_only)
            mark_seen()
            return 0

        # 4. Gate passed: place (live demo) or would-place (dry-run).
        clamped_note = (f" (clamped to minimum 0.01 lots; target risk was ${risk_usd:,.0f})"
                        if clamped else "")
        warn_note = (f" Balance ${balance_usd:,.2f} is under {warn_multiple:.0f}x the "
                     f"${risk_usd:,.0f} risk target." if balance_warn else "")
        if not live:
            log({"strategy": strategy, "action": "would_place", "entry_time": entry_time, "side": side,
                 "instrument": INSTRUMENT, "lots": lots, "entry": entry,
                 "stop": stop, "target": target, "actual_risk_usd": actual_risk,
                 "target_risk_usd": risk_usd, "clamped_min_size": clamped,
                 "balance_usd": balance_usd, "gate": "PASS"})
            send_telegram(
                f"{prefix}🤖 DRY-RUN would place {side} {lots} lots XAUUSD @ ~${entry:,.2f} (market) — "
                f"SL ${stop:,.2f}, TP ${target:,.2f}. Risk ${actual_risk:,.2f} "
                f"(target ${risk_usd:,.0f}). Gate PASS. Balance ${balance_usd:,.2f}."
                + clamped_note + warn_note,
                chat_id, args.print_only)
            mark_seen()
            return 0

        # Live path (demo account only -- guarded above).
        idem = f"auto-{strategy}-{entry_time}-{api_side}"
        tstate["pending_idempotency"] = idem
        save_json(state_path, tstate)
        status, ack = client.open_position(
            INSTRUMENT, api_side, f"{lots:.2f}",
            stop_loss_price=fmt_price(stop), take_profit_price=fmt_price(target),
            comment=f"auto {strategy} {side} {entry_time}", idempotency_key=idem)
        log({"strategy": strategy, "action": "placed", "entry_time": entry_time, "side": side,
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
                    "strategy": strategy,
                    "close_key": f"close-{strategy}-{entry_time}-{api_side}"}
            send_telegram(
                f"{prefix}✅ AUTO {side} {lots} lots placed (operation {ack.get('operation_id')}). "
                f"SL ${stop:,.2f}, TP ${target:,.2f}, risk ${actual_risk:,.2f}.",
                chat_id, args.print_only)
        else:
            send_telegram(
                f"{prefix}⚠️ AUTO {side} {lots} lots NOT accepted ({status}): {ack}. No fill.",
                chat_id, args.print_only)
        mark_seen()
        return 0

    print("no new paper entry to act on")
    return 0


if __name__ == "__main__":
    sys.exit(main())
