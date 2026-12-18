#!/usr/bin/env python3
"""API auto-trader for the XAU/USD M15 retest breakout -- DEMO ONLY.

Ported from the VM auto-trader: logic identical, paths portable.
Reads the demo watcher's state and acts when a NEW demo entry appears.

DEMO ONLY -- HARD GUARD: this package refuses to run unless BOTH the
config account and the credentials account are the demo account
30000281018. The real Cent account must never be used here; its
credentials/config are not in this package at all.

Per new entry:
  1. Snapshot the demo account (balance + open positions).
     Multi-position (2026-12-18, Master B): tracked open positions
     block only at the caps (max 3 open across days, max 3
     entries/day, $300 realised daily loss, via the gate); an UNTRACKED
     real position (manual/unknown) still skips for safety.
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

Exits mirror the paper trade: SL/TP close server-side (no max-hold
timeout since 2026-12-18, Master B decision); on a paper
breakeven_lock exit the trader closes the demo position via the API
(live, if the server-side lock stop did not already close it) or
logs what it would close (dry-run). Asia breakeven+lock (2026-12-14
experiment): when the paper trade arms the lock, the trader moves the
demo stop to the lock price server-side by PATCH-ing the attached
"sltp" order (verified on demo 2026-12-14; both SL+TP sent, TP
preserved), verifies via snapshot, and logs be_stop_moved /
be_stop_move_failed. On any failure the fallback stays: the demo
position keeps its stop and is closed via the API when the paper
breakeven_lock exit fires (existing reconciliation: paper owner gone
+ demo position still open -> close; already-closed server-side is a
no-op). Prime positions are never modified by the lock logic.

Fill slippage (2026-12-15, Master B approved after the first live
demo fill slipped 0.74R and stretched real risk $92.72 -> $161 with
RR ~1.0): the actual fill price (snapshot position open_price) is
recorded for every demo order. New orders: slippage beyond 0.3R
(stop_dist) closes the demo position immediately (paper record
unchanged); smaller slippage beyond $0.05 re-anchors SL/TP to the
fill price at the planned distances via sltp PATCH + snapshot
verify. Existing open positions are reconciled the same way each
cycle (never guard-closed retroactively), idempotently; when the
Asia lock is armed the lock stop wins and only the target is
re-anchored.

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
# same rule, separate tracking. Multi-position entries (2026-12-18,
# Master B): any eligible setup may enter while other trades are
# open; combined caps max 3 entries/day + $300 realised daily loss
# (watcher + risk gate over the shared paper log).
STRATEGY_PREFIX = {"prime": "🟢 PRIME · ", "asia": "🟡 ASIA · "}
# Fill slippage (2026-12-15): guard closes a NEW demo position when
# |fill - paper entry| exceeds this fraction of the stop distance;
# smaller slippage beyond FILL_ADJUST_EPS re-anchors SL/TP to fill.
SLIPPAGE_GUARD_R = 0.3
FILL_ADJUST_EPS = 0.05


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
    """{strategy: [open trades]} from watcher state. Accepts the
    current list shape (multi-position, 2026-12-18), the legacy
    single-dict shape, and the old {pending, active} shape (old
    active is Prime)."""
    def as_list(active):
        if isinstance(active, list):
            return [a for a in active if isinstance(a, dict)]
        if isinstance(active, dict):
            return [active]
        return []
    strategies = paper.get("strategies") if isinstance(paper, dict) else None
    if isinstance(strategies, dict):
        out = {}
        for tag in ("prime", "asia"):
            slot = strategies.get(tag)
            out[tag] = as_list(slot.get("active")) \
                if isinstance(slot, dict) else []
        return out
    return {"prime": as_list(paper.get("active"))
            if isinstance(paper, dict) else [],
            "asia": []}


def trade_key(strategy, entry_time):
    return f"{strategy}|{entry_time}"


def normalize_tstate(tstate):
    """Coerce trader state to multi-position shape in place:
    open_positions [..], seen_entries [keys], per-trade marker
    dicts demo_closed_early_marks / demo_exit_notified_marks.
    Legacy single open_position / last_entry_* / single markers
    migrate in; legacy keys are kept as mirrors of the latest
    values so a rollback still sees one position/marker."""
    if not isinstance(tstate, dict):
        tstate = {}
    positions = tstate.get("open_positions")
    if not isinstance(positions, list):
        positions = []
    positions = [p for p in positions if isinstance(p, dict)]
    legacy_pos = tstate.get("open_position")
    if isinstance(legacy_pos, dict) and legacy_pos not in positions:
        positions.append(legacy_pos)
    tstate["open_positions"] = positions
    seen = tstate.get("seen_entries")
    if not isinstance(seen, list):
        seen = []
    seen = [str(k) for k in seen]
    if tstate.get("last_entry_time"):
        key = trade_key(str(tstate.get("last_entry_strategy",
                                       "prime")),
                        tstate["last_entry_time"])
        if key not in seen:
            seen.append(key)
    tstate["seen_entries"] = seen
    for key in ("demo_closed_early", "demo_exit_notified"):
        marks = tstate.get(key + "_marks")
        if not isinstance(marks, dict):
            marks = {}
        legacy = tstate.get(key)
        if isinstance(legacy, dict) and legacy.get("entry_time"):
            marks.setdefault(
                trade_key(str(legacy.get("strategy", "prime")),
                          legacy["entry_time"]), legacy)
        tstate[key + "_marks"] = marks
    return tstate


def save_tstate(path, tstate):
    """Save with legacy mirrors refreshed (first open position,
    latest markers) for rollback compatibility."""
    normalize_tstate(tstate)
    tstate["open_position"] = (tstate["open_positions"][0]
                               if tstate["open_positions"] else None)
    for key in ("demo_closed_early", "demo_exit_notified"):
        marks = tstate[key + "_marks"]
        tstate[key] = (list(marks.values())[-1] if marks else None)
    save_json(path, tstate)


def add_marker(tstate, key, mark):
    normalize_tstate(tstate)
    tstate[key + "_marks"][trade_key(
        str(mark.get("strategy", "prime")),
        mark.get("entry_time"))] = mark


def slippage_guard_trips(slippage, stop_dist):
    """New-order guard: strictly beyond 0.3R closes; exactly 0.3R
    is kept (and re-anchored)."""
    return stop_dist > 0 and abs(slippage) > SLIPPAGE_GUARD_R * stop_dist


def position_fill_price(position):
    """Actual fill price from a snapshot position, or None.
    Documented field is open_price (decimal string); fallbacks are
    defensive only. A zero/missing price means unknown, never 0."""
    if not isinstance(position, dict):
        return None
    for key in ("open_price", "entry_price", "average_price",
                "avg_price", "fill_price"):
        try:
            value = float(position[key])
        except (KeyError, TypeError, ValueError):
            continue
        if value > 0:
            return value
    return None


def planned_levels(open_pos, owner_active):
    """(direction, paper_entry, stop, target) for the demo position,
    from the owning paper trade, falling back to values stored in
    trader state at placement. None when unknowable."""
    src = owner_active if isinstance(owner_active, dict) else {}
    try:
        direction = int(src.get("dir") or open_pos.get("dir")
                        or (1 if open_pos.get("side") == "LONG" else -1))
        entry = float(src.get("entry", open_pos.get("paper_entry")))
        stop = float(src.get("stop", open_pos.get("planned_stop")))
        target = float(src.get("target", open_pos.get("planned_target")))
    except (TypeError, ValueError):
        return None
    if entry <= 0 or stop <= 0 or target <= 0:
        return None
    return direction, entry, stop, target


def fill_relative_levels(direction, fill, stop_dist, target_dist):
    """SL/TP re-anchored to the fill at the planned distances."""
    if direction == 1:
        return (round(fill - stop_dist, 3), round(fill + target_dist, 3))
    return (round(fill + stop_dist, 3), round(fill - target_dist, 3))


def record_fill(open_pos, fill, paper_entry, stop_dist):
    """Store fill + slippage on the trader-state position record."""
    slippage = round(fill - paper_entry, 3)
    open_pos["fill_price"] = fill
    open_pos["paper_entry"] = paper_entry
    open_pos["slippage"] = slippage
    open_pos["slippage_r"] = (round(abs(slippage) / stop_dist, 4)
                              if stop_dist else None)
    return slippage


def demo_closed_early_mark(entry_time, strategy, reason,
                           slippage_r=None, at=None):
    """Trader-state marker (v1.1.11): demo position closed early
    while the paper trade runs on. Watcher reads it to label the
    later paper exit PAPER ONLY with time/reason (2026-12-16:
    guard closed demo 20:30, unlabelled paper stop alert 21:45
    read as a late Exness stop)."""
    return {"entry_time": entry_time, "strategy": strategy,
            "at": at or datetime.now().astimezone().isoformat(
                timespec="seconds"),
            "reason": reason, "slippage_r": slippage_r}


def handle_fill_reconciliation(client, open_pos, owner_active, live,
                               log, notify):
    """Re-anchor demo SL/TP to the actual fill price (2026-12-15).

    State-based and idempotent like the BE stop-move: runs each
    cycle for the open demo position until fill_adjusted is flagged,
    so it also fixes a position opened before this code existed
    (risk/RR restored, position NOT closed -- the slippage guard
    applies to new orders only, at placement). When the Asia lock
    is armed, the lock stop wins: only the target is re-anchored
    and the stop is sent unchanged. Failure keeps the original
    SL/TP, warns once, and retries next cycle (flag unset,
    deterministic idempotency key). Dry-run logs would_adjust from
    stored fill data, no API write. Returns True when open_pos
    flags changed (caller saves state); sets
    open_pos["slippage_closed"] when a pending guard close (placed
    order whose immediate close failed) finally succeeds."""
    if not open_pos or not owner_active:
        return False
    strategy = str(open_pos.get("strategy", "prime"))
    prefix = STRATEGY_PREFIX.get(strategy, "")
    entry_time = open_pos.get("entry_time")
    levels = planned_levels(open_pos, owner_active)
    if levels is None:
        return False
    direction, paper_entry, planned_stop, planned_target = levels
    stop_dist = abs(paper_entry - planned_stop)
    target_dist = abs(planned_target - paper_entry)
    if stop_dist <= 0 or target_dist <= 0:
        return False
    be_armed = bool(owner_active.get("be_armed")
                    and owner_active.get("be_stop") is not None)

    # Pending guard close from placement (immediate close failed):
    # retry the close before any SL/TP adjustment.
    if open_pos.get("slippage_guard_close") and not live:
        log({"action": "would_close_slippage", "strategy": strategy,
             "position_id": open_pos.get("position_id"),
             "entry_time": entry_time, "paper_entry": paper_entry,
             "fill_price": open_pos.get("fill_price"),
             "slippage": open_pos.get("slippage"),
             "slippage_r": open_pos.get("slippage_r"),
             "guard_r": SLIPPAGE_GUARD_R,
             "note": "dry-run: no real position exists"})
        notify(f"{prefix}🤖 DRY-RUN would close demo position: fill "
               f"slippage {open_pos.get('slippage_r')}R exceeds the "
               f"{SLIPPAGE_GUARD_R}R guard. No real position exists.")
        open_pos["slippage_closed"] = True
        return True
    if open_pos.get("slippage_guard_close") and live:
        try:
            status, ack = client.close_position(
                open_pos["position_id"],
                idempotency_key=f"slippage-close-{strategy}-{entry_time}")
        except Exception as e:
            status, ack = 0, {"exception": str(e)}
        if status in (200, 202):
            log({"action": "slippage_close", "strategy": strategy,
                 "position_id": open_pos.get("position_id"),
                 "entry_time": entry_time, "paper_entry": paper_entry,
                 "fill_price": open_pos.get("fill_price"),
                 "slippage": open_pos.get("slippage"),
                 "slippage_r": open_pos.get("slippage_r"),
                 "close_status": status, "ack": ack, "retry": True})
            notify(f"{prefix}⛔ Demo position closed: fill slippage "
                   f"{open_pos.get('slippage_r')}R exceeded the "
                   f"{SLIPPAGE_GUARD_R}R guard. Paper trade continues "
                   f"for the record; its later exit alert will be "
                   f"labelled PAPER ONLY.")
            open_pos["slippage_closed"] = True
            open_pos["demo_closed_early"] = demo_closed_early_mark(
                entry_time, strategy, "slippage_guard",
                slippage_r=open_pos.get("slippage_r"))
            return True
        log({"action": "slippage_close_failed", "strategy": strategy,
             "position_id": open_pos.get("position_id"),
             "entry_time": entry_time, "close_status": status,
             "ack": ack, "retry": True})
        return False

    if open_pos.get("fill_adjusted"):
        return False

    if not live:
        fill = open_pos.get("fill_price")
        if fill is None:
            return False  # no real fill exists in dry-run
        fill = float(fill)
        new_stop, new_target = fill_relative_levels(
            direction, fill, stop_dist, target_dist)
        if be_armed:
            new_stop = float(owner_active["be_stop"])
        log({"action": "would_adjust", "strategy": strategy,
             "position_id": open_pos.get("position_id"),
             "entry_time": entry_time, "paper_entry": paper_entry,
             "fill_price": fill,
             "slippage": round(fill - paper_entry, 3),
             "new_stop": new_stop, "new_target": new_target,
             "be_armed": be_armed,
             "note": "dry-run: no real position exists"})
        notify(f"{prefix}🤖 DRY-RUN would re-anchor demo SL/TP to "
               f"fill ${fill:,.2f}: SL ${new_stop:,.2f}, "
               f"TP ${new_target:,.2f}. No real position exists.")
        open_pos["fill_adjusted"] = True
        return True

    # Live: server-side truth from a fresh snapshot.
    try:
        status, snap = client.get_snapshot()
    except Exception:
        return False
    if status != 200 or not isinstance(snap, dict):
        return False
    position = next(
        (p for p in (snap.get("positions") or [])
         if str(p.get("position_id")) == str(open_pos.get("position_id"))),
        None)
    if position is None:
        return False  # closed server-side; exit path reconciles
    fill = position_fill_price(position)
    if fill is None:
        if not open_pos.get("fill_unknown_notified"):
            log({"action": "fill_price_unknown", "strategy": strategy,
                 "position_id": open_pos.get("position_id"),
                 "entry_time": entry_time,
                 "note": "snapshot position has no open_price; "
                         "SL/TP left at planned prices"})
            open_pos["fill_unknown_notified"] = True
            return True
        return False
    slippage = record_fill(open_pos, fill, paper_entry, stop_dist)
    sltp = find_sltp_order(snap, open_pos["position_id"])
    if sltp is None:
        if not open_pos.get("fill_adjust_notified"):
            log({"action": "fill_adjust_failed", "strategy": strategy,
                 "position_id": open_pos.get("position_id"),
                 "entry_time": entry_time, "paper_entry": paper_entry,
                 "fill_price": fill, "slippage": slippage,
                 "reason": "sltp_order_not_found"})
            notify(f"{prefix}⚠️ Could not re-anchor demo SL/TP to "
                   f"fill ${fill:,.2f} (sltp_order_not_found). "
                   f"Original SL/TP kept; retrying next cycle.")
            open_pos["fill_adjust_notified"] = True
            return True
        return False
    try:
        current_stop = float(sltp["stop_loss_price"])
        current_target = float(sltp["take_profit_price"])
    except (KeyError, TypeError, ValueError):
        return False
    new_stop, new_target = fill_relative_levels(
        direction, fill, stop_dist, target_dist)
    if be_armed:
        # Lock stop wins; never fight the BE stop-move.
        new_stop = current_stop
    stop_needed = (not be_armed
                   and abs(current_stop - new_stop) > FILL_ADJUST_EPS)
    target_needed = abs(current_target - new_target) > FILL_ADJUST_EPS
    if not stop_needed and not target_needed:
        # Fill matched plan (or already re-anchored): record + flag,
        # no PATCH, no noise.
        open_pos["fill_adjusted"] = True
        open_pos["adjusted_stop"] = current_stop
        open_pos["adjusted_target"] = current_target
        return True
    # Send both prices; the side that needs no change goes unchanged.
    send_stop = new_stop if stop_needed else current_stop
    send_target = new_target if target_needed else current_target
    try:
        res = client.modify_sltp(
            open_pos["position_id"], send_stop, send_target,
            idempotency_key=f"fill-adjust-{strategy}-{entry_time}")
    except Exception as e:
        res = {"ok": False, "error": f"exception: {e}"}
    verified = False
    if res.get("ok"):
        try:
            s2, snap2 = client.get_snapshot()
            sltp2 = find_sltp_order(snap2, open_pos["position_id"]) \
                if s2 == 200 else None
            verified = bool(
                sltp2
                and abs(float(sltp2["stop_loss_price"]) - send_stop) <= 0.001
                and abs(float(sltp2["take_profit_price"])
                        - send_target) <= 0.001)
        except Exception:
            verified = False
    if res.get("ok") and verified:
        log({"action": "fill_adjusted", "strategy": strategy,
             "position_id": open_pos.get("position_id"),
             "entry_time": entry_time, "paper_entry": paper_entry,
             "fill_price": fill, "slippage": slippage,
             "slippage_r": open_pos.get("slippage_r"),
             "old_stop": current_stop, "new_stop": send_stop,
             "old_target": current_target, "new_target": send_target,
             "be_armed": be_armed, "already": bool(res.get("already")),
             "order_id": res.get("order_id")})
        notify(f"{prefix}🎯 Demo SL/TP re-anchored to fill "
               f"${fill:,.2f} (paper ${paper_entry:,.2f}, slippage "
               f"${slippage:+,.2f}): SL ${send_stop:,.2f}, "
               f"TP ${send_target:,.2f}. Planned risk/RR restored.")
        open_pos["fill_adjusted"] = True
        open_pos["adjusted_stop"] = send_stop
        open_pos["adjusted_target"] = send_target
        return True
    reason = res.get("error") or "verify_mismatch"
    log({"action": "fill_adjust_failed", "strategy": strategy,
         "position_id": open_pos.get("position_id"),
         "entry_time": entry_time, "paper_entry": paper_entry,
         "fill_price": fill, "slippage": slippage, "reason": reason,
         "status": res.get("status"), "ack": res.get("ack"),
         "note": "original SL/TP kept; retry next cycle"})
    if not open_pos.get("fill_adjust_notified"):
        notify(f"{prefix}⚠️ Could not re-anchor demo SL/TP to fill "
               f"${fill:,.2f} ({reason}). Original SL/TP kept; "
               f"retrying next cycle.")
        open_pos["fill_adjust_notified"] = True
        return True
    return False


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

    tstate = normalize_tstate(load_json(
        state_path, {"last_entry_time": None, "open_position": None}))
    paper = load_json(paper_state, {"last_bar": None, "pending": None,
                                    "active": []})
    actives = paper_actives(paper)  # {strategy: [open paper trades]}

    def log(event):
        event["at"] = now
        event["mode"] = mode
        append_log(log_path, event)
        print(json.dumps(event))

    def owner_active_for(open_pos):
        """The paper trade owning this demo position, or None."""
        owner = str(open_pos.get("strategy", "prime"))
        for trade in actives.get(owner, []):
            if str(trade.get("entry_time")) == str(
                    open_pos.get("entry_time")):
                return trade
        return None

    # --- exits: reconcile every tracked demo position whose paper
    # trade has closed (matched by entry_time + strategy), even
    # while other trades remain open (multi-position). ---
    for open_pos in list(tstate["open_positions"]):
        owner = str(open_pos.get("strategy", "prime"))
        if owner_active_for(open_pos) is not None:
            continue
        ex = latest_exit_for(paper_log, open_pos.get("entry_time"),
                             owner)
        outcome = (ex or {}).get("outcome", "unknown")
        prefix = STRATEGY_PREFIX.get(owner, "")
        if live:
            status, snap = client.get_snapshot()
            still_open = []
            if status == 200:
                still_open = [p for p in snap.get("positions", [])
                              if str(p.get("position_id")) == str(
                                  open_pos.get("position_id"))]
            if still_open:
                s2, ack = client.close_position(
                    open_pos["position_id"],
                    idempotency_key=open_pos.get("close_key") or None)
                log({"action": "close", "strategy": owner,
                     "position_id": open_pos.get("position_id"),
                     "entry_time": open_pos.get("entry_time"),
                     "outcome": outcome, "close_status": s2,
                     "ack": ack})
                send_telegram(
                    f"{prefix}🔒 AUTO closed {open_pos['side']} "
                    f"(paper exit: {outcome}).",
                    chat_id, args.print_only)
            else:
                log({"action": "already_closed", "strategy": owner,
                     "position_id": open_pos.get("position_id"),
                     "entry_time": open_pos.get("entry_time"),
                     "outcome": outcome})
        else:
            # Asia breakeven_lock exits may have no server-side close
            # at the paper price, so live mode closes via API;
            # dry-run logs the same would-close. (No timeout exit
            # since 2026-12-18.)
            api_close = outcome == "breakeven_lock"
            log({"action": "would_close" if api_close
                 else "exit_observed",
                 "strategy": owner,
                 "position_id": open_pos.get("position_id"),
                 "entry_time": open_pos.get("entry_time"),
                 "outcome": outcome,
                 "note": "dry-run: no real position exists"})
            if api_close:
                send_telegram(
                    f"{prefix}🤖 DRY-RUN would close position "
                    f"(paper {outcome} exit). "
                    f"No real position exists.",
                    chat_id, args.print_only)
        tstate["open_positions"].remove(open_pos)
        save_tstate(state_path, tstate)

    # --- Fill slippage + Asia BE stop-move, per still-open trade.
    # Fill reconciliation runs before the BE stop-move so an armed
    # lock then moves the stop preserving the fill-relative
    # target; reconciliation never touches an armed lock stop. ---
    for open_pos in list(tstate["open_positions"]):
        owner_active = owner_active_for(open_pos)
        if owner_active is None:
            continue
        if handle_fill_reconciliation(
                client, open_pos, owner_active, live, log,
                lambda text: send_telegram(text, chat_id,
                                           args.print_only)):
            if open_pos.get("slippage_closed"):
                if open_pos.get("demo_closed_early"):
                    add_marker(tstate, "demo_closed_early",
                               open_pos["demo_closed_early"])
                if open_pos in tstate["open_positions"]:
                    tstate["open_positions"].remove(open_pos)
                save_tstate(state_path, tstate)
                continue
            save_tstate(state_path, tstate)
        if handle_be_stop_move(
                client, open_pos, owner_active, live, log,
                lambda text: send_telegram(text, chat_id,
                                           args.print_only)):
            save_tstate(state_path, tstate)

    # --- entries: every new paper trade not yet seen, Prime first
    # then Asia, chronological within a strategy. Multi-position:
    # the gate enforces max 3 open across days, max 3 entries/day
    # + $300 realised daily loss combined. ---
    seen = set(tstate["seen_entries"])
    new_entries = []
    for tag in ("prime", "asia"):
        for trade in actives[tag]:
            if trade_key(tag, trade.get("entry_time")) not in seen:
                new_entries.append((tag, trade))
    if not new_entries:
        print("no new paper entry to act on")
        return 0

    for strategy, active in new_entries:
        prefix = STRATEGY_PREFIX.get(strategy, "")
        entry_time = str(active["entry_time"])

        def mark_seen(strategy=strategy, entry_time=entry_time):
            key = trade_key(strategy, entry_time)
            if key not in tstate["seen_entries"]:
                tstate["seen_entries"].append(key)
            tstate["last_entry_time"] = entry_time
            tstate["last_entry_strategy"] = strategy
            save_tstate(state_path, tstate)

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

        # 1. Snapshot: demo positions + balance. Transient failure
        # -> retry later (entry stays unseen).
        try:
            status, snap = client.get_snapshot()
        except (FileNotFoundError, PermissionError, ValueError,
                RuntimeError) as e:
            print(f"snapshot unavailable, retry later: {e}",
                  file=sys.stderr)
            return 1
        if status != 200:
            print(f"snapshot failed ({status}): {snap}, retry later",
                  file=sys.stderr)
            return 1
        positions = snap.get("positions", []) or []
        raw_balance = float(snap.get("account_state", {}).get(
            "balance", 0))
        balance_usd = raw_balance  # demo account is USD, not USC

        # Tracked positions are ours and never block. An untracked
        # real position is unknown/manual: skip for safety.
        tracked_ids = {str(p.get("position_id"))
                       for p in tstate["open_positions"]}
        untracked = [p for p in positions
                     if str(p.get("position_id")) not in tracked_ids]
        if untracked:
            log({"strategy": strategy, "action": "skipped",
                 "reason": "untracked_real_position_open",
                 "entry_time": entry_time, "side": side,
                 "real_positions": len(positions),
                 "untracked_positions": len(untracked)})
            send_telegram(
                f"{prefix}⛔ AUTO skipped {side} entry: an untracked "
                f"real position is open. Check the account before "
                f"trading again.", chat_id, args.print_only)
            mark_seen()
            continue

        # 2. Balance guard.
        if balance_usd < actual_risk:
            log({"strategy": strategy, "action": "blocked",
                 "reason": "balance_too_low",
                 "entry_time": entry_time, "side": side,
                 "lots": lots, "actual_risk_usd": actual_risk,
                 "balance_usd": balance_usd})
            send_telegram(
                f"{prefix}⛔ AUTO order BLOCKED — {side} {lots} lots: "
                f"balance ${balance_usd:,.2f} is under the "
                f"${actual_risk:,.2f} risk. No order sent.",
                chat_id, args.print_only)
            mark_seen()
            continue
        balance_warn = balance_usd < warn_multiple * risk_usd

        # 3. Risk gate (mirror entry excluded from the paper log).
        filtered = filtered_paper_log(paper_log, entry_time, strategy)
        try:
            res = gate_check([order], gate_cfg, paper_log=filtered,
                             today=entry_time[:10])
        finally:
            Path(filtered).unlink(missing_ok=True)
        verdict = res["results"][0]["verdict"] if res["results"] \
            else "BLOCK"
        reasons = res["results"][0]["reasons"] if res["results"] \
            else ["no verdict"]
        if verdict != "PASS":
            log({"strategy": strategy, "action": "blocked",
                 "reason": "risk_gate", "entry_time": entry_time,
                 "side": side, "lots": lots,
                 "actual_risk_usd": actual_risk,
                 "gate_reasons": reasons})
            send_telegram(
                f"{prefix}⛔ AUTO order BLOCKED — {side} {lots} lots "
                f"@ ${entry:,.2f}: " + "; ".join(reasons)
                + ". No order sent.", chat_id, args.print_only)
            mark_seen()
            continue

        # 4. Gate passed: place (live demo) or would-place (dry-run).
        clamped_note = (f" (clamped to minimum 0.01 lots; target "
                        f"risk was ${risk_usd:,.0f})" if clamped
                        else "")
        warn_note = (f" Balance ${balance_usd:,.2f} is under "
                     f"{warn_multiple:.0f}x the ${risk_usd:,.0f} "
                     f"risk target." if balance_warn else "")
        if not live:
            log({"strategy": strategy, "action": "would_place",
                 "entry_time": entry_time, "side": side,
                 "instrument": INSTRUMENT, "lots": lots,
                 "entry": entry, "stop": stop, "target": target,
                 "actual_risk_usd": actual_risk,
                 "target_risk_usd": risk_usd,
                 "clamped_min_size": clamped,
                 "balance_usd": balance_usd, "gate": "PASS"})
            send_telegram(
                f"{prefix}🤖 DRY-RUN would place {side} {lots} lots "
                f"XAUUSD @ ~${entry:,.2f} (market) — "
                f"SL ${stop:,.2f}, TP ${target:,.2f}. "
                f"Risk ${actual_risk:,.2f} (target ${risk_usd:,.0f}). "
                f"Gate PASS. Balance ${balance_usd:,.2f}."
                + clamped_note + warn_note,
                chat_id, args.print_only)
            mark_seen()
            continue

        # Live path (demo account only -- guarded above).
        idem = f"auto-{strategy}-{entry_time}-{api_side}"
        tstate["pending_idempotency"] = idem
        save_tstate(state_path, tstate)
        status, ack = client.open_position(
            INSTRUMENT, api_side, f"{lots:.2f}",
            stop_loss_price=fmt_price(stop),
            take_profit_price=fmt_price(target),
            comment=f"auto {strategy} {side} {entry_time}",
            idempotency_key=idem)
        log({"strategy": strategy, "action": "placed",
             "entry_time": entry_time, "side": side, "lots": lots,
             "entry": entry, "stop": stop, "target": target,
             "actual_risk_usd": actual_risk, "open_status": status,
             "ack": ack})
        if status == 202:
            pre_ids = {str(p.get("position_id")) for p in positions}
            try:
                s2, snap2 = client.get_snapshot()
                new_pos = [p for p in (snap2.get("positions", [])
                                       or [])
                           if str(p.get("position_id"))
                           not in pre_ids]
            except Exception:
                new_pos = []
            fill = position_fill_price(new_pos[0]) if new_pos else None
            slippage = slippage_r = None
            if fill is not None:
                slippage = round(fill - entry, 3)
                slippage_r = round(abs(slippage) / stop_dist, 4) \
                    if stop_dist else None
            log({"strategy": strategy, "action": "fill_recorded",
                 "entry_time": entry_time, "side": side,
                 "lots": lots, "paper_entry": entry,
                 "fill_price": fill, "slippage": slippage,
                 "slippage_r": slippage_r,
                 "position_id": (str(new_pos[0].get("position_id"))
                                 if new_pos else None)})
            open_record = None
            if new_pos:
                open_record = {
                    "position_id": str(new_pos[0].get("position_id")),
                    "entry_time": entry_time, "side": side,
                    "strategy": strategy, "dir": direction,
                    "paper_entry": entry, "planned_stop": stop,
                    "planned_target": target, "lots": lots,
                    "close_key":
                        f"close-{strategy}-{entry_time}-{api_side}"}
                if fill is not None:
                    record_fill(open_record, fill, entry, stop_dist)
                tstate["open_positions"].append(open_record)
            fill_note = (f" Fill ${fill:,.2f} (slippage "
                         f"${slippage:+,.2f}, {slippage_r}R)."
                         if fill is not None else
                         " Fill price not in snapshot yet; "
                         "reconciliation will check next cycle.")
            send_telegram(
                f"{prefix}✅ AUTO {side} {lots} lots placed "
                f"(operation {ack.get('operation_id')}). "
                f"SL ${stop:,.2f}, TP ${target:,.2f}, "
                f"risk ${actual_risk:,.2f}." + fill_note,
                chat_id, args.print_only)
            # Slippage guard FIRST (new orders only): beyond 0.3R
            # the plan is too distorted to keep -- close THIS demo
            # position; paper record continues, other positions
            # untouched, seen-entries prevents any re-entry.
            if (open_record is not None and fill is not None
                    and slippage_guard_trips(slippage, stop_dist)):
                try:
                    cs, cack = client.close_position(
                        open_record["position_id"],
                        idempotency_key=
                        f"slippage-close-{strategy}-{entry_time}")
                except Exception as e:
                    cs, cack = 0, {"exception": str(e)}
                if cs in (200, 202):
                    log({"action": "slippage_close",
                         "strategy": strategy,
                         "position_id": open_record["position_id"],
                         "entry_time": entry_time,
                         "paper_entry": entry, "fill_price": fill,
                         "slippage": slippage,
                         "slippage_r": slippage_r,
                         "guard_r": SLIPPAGE_GUARD_R,
                         "close_status": cs, "ack": cack})
                    send_telegram(
                        f"{prefix}⛔ Demo position closed immediately: "
                        f"fill ${fill:,.2f} slipped "
                        f"${slippage:+,.2f} ({slippage_r}R) from "
                        f"paper entry ${entry:,.2f}, beyond the "
                        f"{SLIPPAGE_GUARD_R}R guard. Paper trade "
                        f"continues for the record; its later exit "
                        f"alert will be labelled PAPER ONLY.",
                        chat_id, args.print_only)
                    add_marker(tstate, "demo_closed_early",
                               demo_closed_early_mark(
                                   entry_time, strategy,
                                   "slippage_guard",
                                   slippage_r=slippage_r, at=now))
                    tstate["open_positions"].remove(open_record)
                else:
                    log({"action": "slippage_close_failed",
                         "strategy": strategy,
                         "position_id": open_record["position_id"],
                         "entry_time": entry_time,
                         "paper_entry": entry, "fill_price": fill,
                         "slippage": slippage,
                         "slippage_r": slippage_r,
                         "close_status": cs, "ack": cack,
                         "note": "close retried next cycle"})
                    send_telegram(
                        f"{prefix}⚠️ Fill slippage {slippage_r}R "
                        f"exceeds the {SLIPPAGE_GUARD_R}R guard but "
                        f"the demo close failed ({cs}); retrying "
                        f"next cycle.", chat_id, args.print_only)
                    open_record["slippage_guard_close"] = True
                save_tstate(state_path, tstate)
            elif open_record is not None:
                # Smaller slippage: re-anchor SL/TP to the fill now.
                handle_fill_reconciliation(
                    client, open_record, active, True, log,
                    lambda text: send_telegram(text, chat_id,
                                               args.print_only))
                save_tstate(state_path, tstate)
        else:
            send_telegram(
                f"{prefix}⚠️ AUTO {side} {lots} lots NOT accepted "
                f"({status}): {ack}. No fill.",
                chat_id, args.print_only)
        mark_seen()
    return 0


if __name__ == "__main__":
    sys.exit(main())
