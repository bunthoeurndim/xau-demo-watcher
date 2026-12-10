#!/usr/bin/env python3
"""Demo watcher: XAU/USD M15 breakout on EXNESS candles (v13 rule).

Stdlib-only port of the VM watcher -- no pandas, so the phone build
stays light. Rule logic is IDENTICAL to the original:
  Donchian 30-bar breakout close, wait up to 8 bars for a pullback to the
  breakout level, enter at that bar's close. Stop 1.0x ATR(14), target
  2.5x stop, max 20 bars. $100 risk/trade. Entry only in prime hours
  (18:00-23:00 Asia/Phnom_Penh). Lots floored (never rounded up).
  v13 USD-bias filter: entries only WITH the dollar trend (EUR/USD daily
  close vs 10-day MA, prior-day read from the demo account's Exness
  EURUSD D1 feed; longs only when EUR/USD above its MA, shorts only
  when below). Blocked entries are logged, no Telegram alert.
Feeds the demo auto-trader: state in $DATA_DIR/demo_state.json, log in
$DATA_DIR/demo_paper_trades.jsonl. Telegram alerts are tagged DEMO and
sent direct to api.telegram.org (see telegram.py). No Muse helper.

Usage:
  exness_watcher.py [--dry-run] [--force] [--digest]
  --dry-run prints alerts instead of sending them.
  --force runs even outside prime hours (first live initialization).
  --digest sends the morning demo daily report (runs outside prime).
"""
import argparse
import json
import math
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from exness_client import ExnessClient, data_dir, load_credentials  # noqa: E402
from telegram import send_telegram  # noqa: E402

try:
    from zoneinfo import ZoneInfo
    PP = ZoneInfo("Asia/Phnom_Penh")
except Exception:  # tzdata missing (Alpine without tzdata)
    PP = timezone(timedelta(hours=7))

TZ_NAME = "Asia/Phnom_Penh"
RISK_USD = 100
LOOKBACK = 30
RETEST_WINDOW = 12
TARGET_MULT = 2.5
MAX_BARS = 20
COST = 0.30
USD_MA = 10
DEMO_ACCOUNT_ID = "30000281018"


def state_path():
    return data_dir() / "demo_state.json"


def log_path():
    return data_dir() / "demo_paper_trades.jsonl"


def bias_cache_path():
    return data_dir() / "eurusd_bias_cache.json"


def trader_log_path():
    return data_dir() / "auto_trades_demo.jsonl"


def creds_path():
    return os.environ.get("EXNESS_CREDENTIALS_FILE", "") or None


def fmt_dt(dt):
    """'2026-12-04 20:30:00+07:00' -- same string pandas produced, so
    state/log files stay compatible with the VM watcher."""
    return dt.isoformat(sep=" ")


def parse_dt(raw):
    dt = datetime.fromisoformat(str(raw).strip())
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=PP)
    return dt.astimezone(PP)


def now_pp():
    return datetime.now(tz=PP)


def usd_bias():
    """USD-bias read for v13: +1 = dollar weakening (longs only),
    -1 = strengthening (shorts only), 0 = no read (fail open).
    EUR/USD daily close of the last completed UTC day vs its 10-day MA,
    from the demo account's own Exness feed. Cached per UTC date."""
    today = datetime.now(timezone.utc).date().isoformat()
    cache = bias_cache_path()
    if cache.exists():
        try:
            with open(cache) as f:
                c = json.load(f)
            if c.get("as_of") == today:
                return c.get("bias", 0), c
        except (ValueError, KeyError):
            pass
    try:
        creds = load_credentials(creds_path())
        client = ExnessClient(creds=creds)
        now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        status, res = client.get_candles("EURUSD", timeframe="D1",
                                         price_type="bid", count=-30,
                                         from_dt=now_utc)
        if status != 200:
            raise RuntimeError(f"EURUSD D1 failed ({status})")
        bars = res.get("candles", [])
        closes = [float(b["close"]) for b in bars]
        if len(closes) < USD_MA + 1:
            raise RuntimeError(f"only {len(closes)} EURUSD daily bars")
        read_close = closes[-2]  # last completed day; [-1] is today, in progress
        ma = sum(closes[-USD_MA - 1:-1]) / USD_MA
        bias = 1 if read_close > ma else (-1 if read_close < ma else 0)
        info = {"as_of": today, "read_date": bars[-2]["time"][:10],
                "read_close": read_close, "ma10": round(ma, 5), "bias": bias}
        cache.parent.mkdir(parents=True, exist_ok=True)
        with open(cache, "w") as f:
            json.dump(info, f)
        return bias, info
    except Exception as e:
        print(f"usd_bias unavailable, failing open: {e}", file=sys.stderr)
        return 0, None


def fetch_candles():
    """Last ~120 M15 bid bars from the demo account's Exness feed.
    Returns a list of bar dicts sorted by time (Phnom Penh)."""
    creds = load_credentials(creds_path())
    client = ExnessClient(creds=creds)
    from_dt = (datetime.now(timezone.utc) - timedelta(hours=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    status, res = client.get_candles("XAUUSD", timeframe="M15", price_type="bid",
                                     count=120, from_dt=from_dt)
    if status != 200:
        raise RuntimeError(f"Exness candles failed ({status}): {res}")
    bars = res.get("candles", [])
    if not bars:
        raise RuntimeError("Exness returned no candles")
    out = []
    for b in bars:
        out.append({
            "time": parse_dt(b["time"]),
            "open": float(b["open"]), "high": float(b["high"]),
            "low": float(b["low"]), "close": float(b["close"]),
        })
    out.sort(key=lambda b: b["time"])
    return out


def compute_indicators(bars):
    """Donchian upper/lower (prior 30 bars) and ATR(14) per bar.
    Mirrors the pandas original exactly: upper/lower need 30 prior bars,
    ATR needs 14 true-range values; earlier bars get None. True range of
    the first bar is high-low (no previous close yet)."""
    n = len(bars)
    tr = []
    for i, b in enumerate(bars):
        hl = b["high"] - b["low"]
        if i == 0:
            tr.append(hl)
        else:
            prev_close = bars[i - 1]["close"]
            tr.append(max(hl, abs(b["high"] - prev_close),
                          abs(b["low"] - prev_close)))
    out = []
    for i, b in enumerate(bars):
        upper = lower = atr = None
        if i >= LOOKBACK:
            upper = max(x["high"] for x in bars[i - LOOKBACK:i])
            lower = min(x["low"] for x in bars[i - LOOKBACK:i])
        if i >= 13:
            atr = sum(tr[i - 13:i + 1]) / 14.0
        out.append({**b, "upper": upper, "lower": lower, "atr": atr})
    return out


def send_alert(text, chat_id, dry_run):
    if dry_run:
        print(f"[ALERT] {text}")
        return True
    ok = send_telegram(text, chat_id=chat_id)
    if not ok:
        print("telegram send failed", file=sys.stderr)
    return ok


def maybe_alert(text, bar_time, chat_id, dry_run, now):
    if dry_run or (now - bar_time) <= timedelta(minutes=30):
        return send_alert(text, chat_id, dry_run)
    print(f"[SKIPPED stale alert] {text}")
    return False


def log_event(event):
    p = log_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a") as f:
        f.write(json.dumps(event) + "\n")


def load_state():
    p = state_path()
    if p.exists():
        with open(p) as f:
            return json.load(f)
    return {"last_bar": None, "pending": None, "active": None}


def save_state(state):
    p = state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w") as f:
        json.dump(state, f, indent=2)


def floor_lots(stop_dist):
    raw = RISK_USD / stop_dist / 100.0
    lots = math.floor(raw * 100) / 100.0
    return max(lots, 0.01)


def load_events():
    events = []
    p = log_path()
    if p.exists():
        with open(p) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                    ev["_t"] = parse_dt(ev["time"])
                except (ValueError, KeyError):
                    continue
                events.append(ev)
    return events


# Target for moving demo -> real money (set 2026-12-03, Naomi's ask).
TARGET = {
    "start_date": "2026-12-03",
    "min_trades": 40,
    "min_weeks": 4,
    "min_expectancy_R": 0.10,
    "min_profit_factor": 1.10,
    "min_win_rate_pct": 35,
    "max_drawdown_R": 10.0,
}
BACKTEST = {"trades": 118, "expectancy_R": 0.38, "win_rate_pct": 46.6,
            "profit_factor": 1.74, "max_drawdown_R": 5.4}


def demo_digest_text(state):
    """One detailed, readable daily report for the DEMO account."""
    now = now_pp()
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday = today - timedelta(days=1)
    events = load_events()
    day = [e for e in events
           if e["_t"].date() == yesterday.date()
           or (e["_t"].date() == today.date() and e["_t"] <= now)]
    setups = [e for e in day if e.get("type") == "setup"]
    entries = [e for e in day if e.get("type") == "entry"]
    exits = [e for e in day if e.get("type") == "exit"]
    day_r = sum(e.get("net_R", 0) for e in exits)
    day_usd = sum(e.get("pnl_usd", 0) for e in exits)
    all_exits = [e for e in events if e.get("type") == "exit"]
    tot_r = sum(e.get("net_R", 0) for e in all_exits)
    tot_usd = sum(e.get("pnl_usd", 0) for e in all_exits)
    n = len(all_exits)
    wins = [e for e in all_exits if e.get("net_R", 0) > 0]
    win_pct = round(100 * len(wins) / n) if n else 0
    exp_r = round(tot_r / n, 2) if n else 0.0
    gross_win = sum(e.get("net_R", 0) for e in wins)
    gross_loss = sum(-e.get("net_R", 0) for e in all_exits if e.get("net_R", 0) <= 0)
    pf = round(gross_win / gross_loss, 2) if gross_loss else None
    cum, dd = 0.0, 0.0
    peak = 0.0
    for e in all_exits:
        cum += e.get("net_R", 0)
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    dd = round(dd, 1)
    streak, streak_dir = 0, None
    for e in reversed(all_exits):
        d = "W" if e.get("net_R", 0) > 0 else "L"
        if streak_dir is None:
            streak_dir, streak = d, 1
        elif d == streak_dir:
            streak += 1
        else:
            break

    balance = equity = None
    open_positions = []
    try:
        creds = load_credentials(creds_path())
        client = ExnessClient(creds=creds)
        s, snap = client.get_snapshot()
        if s == 200:
            st = snap.get("account_state", {})
            balance = float(st.get("balance", 0))
            equity = float(st.get("equity", 0))
            open_positions = snap.get("positions", []) or []
    except Exception as e:
        print(f"digest snapshot failed: {e}", file=sys.stderr)

    ops_issues = 0
    tlog = trader_log_path()
    if tlog.exists():
        with open(tlog) as f:
            for line in f:
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if ev.get("action") in ("blocked", "skipped"):
                    ops_issues += 1

    def hhmm(t):
        return fmt_dt(t)[11:16]

    L = [f"📋 Demo daily — {yesterday.strftime('%a %b %d')}"]
    if balance is not None:
        unreal = equity - balance
        L.append(f"💰 Balance ${balance:,.2f} · Equity ${equity:,.2f} "
                 f"(unrealized {unreal:+.2f}$)")
    else:
        L.append("💰 Balance: n/a (snapshot failed)")
    active = state.get("active")
    if active:
        side = "LONG" if active["dir"] == 1 else "SHORT"
        L.append(f"📌 Open: {side} ${active['entry']:,.2f} "
                 f"(SL ${active['stop']:,.2f} · TP ${active['target']:,.2f} · "
                 f"{active.get('bars_held', 0)} bars held)")
    else:
        L.append("📌 Open: none")
    L.append("")
    L.append(f"Yesterday ({yesterday.strftime('%a %b %d')})")
    L.append("Setups (%d): %s" % (len(setups), " · ".join(
        f"{e['side']} ${e['level']:,.2f} {hhmm(e['_t'])}" for e in setups) or "—"))
    L.append("Entries (%d): %s" % (len(entries), " · ".join(
        f"{e['side']} ${e['entry']:,.2f} {hhmm(e['_t'])}" for e in entries) or "—"))
    if exits:
        parts = []
        for e in exits:
            icon = "🎯" if e["outcome"] == "target" else ("🛑" if e["outcome"] == "stop" else "⏱️")
            parts.append(f"{icon} {e['side']} {e['outcome']} {e['net_R']:+.2f}R ({e['pnl_usd']:+d}$) {hhmm(e['_t'])}")
        L.append("Exits (%d): %s" % (len(exits), " · ".join(parts)))
    else:
        L.append("Exits (0)")
    blocked = [e for e in day if e.get("type") == "blocked"]
    if blocked:
        L.append("Blocked by USD bias (%d): %s" % (len(blocked), " · ".join(
            f"{e['side']} ${e['entry']:,.2f} {hhmm(e['_t'])}" for e in blocked)))
    L.append(f"Day net: {day_r:+.2f}R ({day_usd:+d}$)")
    L.append("")
    L.append("Running (demo)")
    L.append(f"• {n} trades · {len(wins)} wins ({win_pct}%) · {tot_r:+.2f}R ({tot_usd:+d}$)")
    L.append(f"• Expectancy {exp_r:+.2f}R/trade · PF {pf if pf is not None else '—'} · Max DD {dd:.1f}R")
    if n:
        L.append(f"• Streak: {streak} {('wins' if streak_dir == 'W' else 'losses')} in a row")
    L.append("")
    L.append(f"vs backtest v13 ({BACKTEST['trades']} trades)")
    if n:
        L.append(f"• Expectancy {exp_r:+.2f}R vs +{BACKTEST['expectancy_R']:.2f}R "
                 f"{'✓' if exp_r >= BACKTEST['expectancy_R'] else ('~' if exp_r > 0 else '✗')}")
        L.append(f"• Win {win_pct}% vs {BACKTEST['win_rate_pct']:.0f}% · "
                 f"PF {pf if pf is not None else '—'} vs {BACKTEST['profit_factor']}")
    else:
        L.append("• No demo trades yet — comparison starts with the first trade.")
    L.append("")
    start = datetime.fromisoformat(TARGET["start_date"]).replace(tzinfo=PP)
    weeks = max((now - start).days / 7.0, 0)
    checks = [
        (f"{n}/{TARGET['min_trades']} trades", n >= TARGET["min_trades"]),
        (f"{weeks:.1f}/{TARGET['min_weeks']} weeks", weeks >= TARGET["min_weeks"]),
        (f"expectancy {exp_r:+.2f}R (need ≥ +{TARGET['min_expectancy_R']:.2f}R)",
         exp_r >= TARGET["min_expectancy_R"]),
        (f"PF {pf if pf is not None else '—'} (need ≥ {TARGET['min_profit_factor']})",
         (pf or 0) >= TARGET["min_profit_factor"]),
        (f"win {win_pct}% (need ≥ {TARGET['min_win_rate_pct']}%)",
         win_pct >= TARGET["min_win_rate_pct"]),
        (f"max DD {dd:.1f}R (need ≤ {TARGET['max_drawdown_R']:.0f}R)",
         dd <= TARGET["max_drawdown_R"]),
        (f"operational clean ({ops_issues} blocked/skipped)", ops_issues == 0),
    ]
    passed = sum(1 for _, ok in checks if ok)
    L.append(f"🎯 Target for real money: {passed}/{len(checks)} checks passed")
    for label, ok in checks:
        L.append(f"  {'✓' if ok else '·'} {label}")
    if passed == len(checks):
        L.append("Status: TARGET MET — ready for tiny real trades (0.01 lots first).")
    else:
        left = TARGET["min_trades"] - n
        L.append(f"Status: not yet — {max(left, 0)} more trades to the sample size.")
    return "\n".join(L)


def advance_state(ind_bars, state, now, chat_id, dry_run):
    """Run the v13 state machine over closed bars newer than
    state['last_bar']. Mutates and saves state, logs events, sends
    alerts. Returns (state, processed_count)."""
    closed = ind_bars[:-1]  # latest bar is still forming; only closed count
    if not closed:
        print("no closed bars", file=sys.stderr)
        return state, 0
    if state.get("last_bar") is None:
        state["last_bar"] = fmt_dt(closed[-1]["time"])
        save_state(state)
        print(f"initialized state at {state['last_bar']} (no alerts on first run)")
        return state, 0
    last_bar = parse_dt(state["last_bar"])
    new_bars = [b for b in closed if b["time"] > last_bar]
    if not new_bars:
        print(f"no new bars since {state['last_bar']}")
        return state, 0

    for row in new_bars:
        t = row["time"]
        if row.get("upper") is None or row.get("atr") is None:
            continue
        hour = t.hour
        in_prime = 18 <= hour < 24

        # 1. Active demo trade: check exit on this bar.
        if state.get("active"):
            a = state["active"]
            direction = a["dir"]
            stop, target = a["stop"], a["target"]
            hit_stop = (row["low"] <= stop) if direction == 1 else (row["high"] >= stop)
            hit_tgt = (row["high"] >= target) if direction == 1 else (row["low"] <= target)
            a["bars_held"] += 1
            outcome = None
            exit_price = None
            if hit_stop and hit_tgt:
                outcome, exit_price = "stop", stop
            elif hit_stop:
                outcome, exit_price = "stop", stop
            elif hit_tgt:
                outcome, exit_price = "target", target
            elif a["bars_held"] >= MAX_BARS:
                outcome, exit_price = "timeout", float(row["close"])
            if outcome:
                gross_r = direction * (exit_price - a["entry"]) / a["stop_dist"]
                net_r = gross_r - COST / a["stop_dist"]
                pnl = round(net_r * RISK_USD)
                side = "LONG" if direction == 1 else "SHORT"
                icon = "🎯" if outcome == "target" else ("🛑" if outcome == "stop" else "⏱️")
                text = (f"{icon} DEMO {side} closed: {outcome.upper()} @ ${exit_price:,.2f} — "
                        f"{net_r:+.2f}R ({pnl:+d}$). Entry ${a['entry']:,.2f}, "
                        f"{a['bars_held']} bars held.")
                maybe_alert(text, t, chat_id, dry_run, now)
                log_event({"type": "exit", "time": fmt_dt(t), "side": side,
                           "outcome": outcome, "exit_price": round(exit_price, 2),
                           "net_R": round(net_r, 2), "pnl_usd": pnl,
                           "entry": a["entry"], "entry_time": a["entry_time"]})
                state["active"] = None
            state["last_bar"] = fmt_dt(t)
            save_state(state)
            continue

        # 2. Pending retest: check touch on this bar.
        if state.get("pending"):
            p = state["pending"]
            direction = p["dir"]
            touched = (row["low"] <= p["level"]) if direction == 1 else (row["high"] >= p["level"])
            expired = t > parse_dt(p["deadline"])
            if touched and in_prime:
                entry = float(row["close"])
                stop_dist = p["atr"]
                if stop_dist < 2.0:
                    log_event({"type": "stop_too_small", "time": fmt_dt(t),
                               "side": "LONG" if direction == 1 else "SHORT",
                               "level": p["level"], "atr": stop_dist})
                    state["pending"] = None
                    state["last_bar"] = fmt_dt(t)
                    save_state(state)
                    continue
                bias, _info = usd_bias()
                if bias != 0 and bias != direction:
                    log_event({"type": "blocked", "time": fmt_dt(t),
                               "side": "LONG" if direction == 1 else "SHORT",
                               "reason": "usd_bias",
                               "entry": round(entry, 2), "level": p["level"]})
                    state["pending"] = None
                    state["last_bar"] = fmt_dt(t)
                    save_state(state)
                    continue
                stop = entry - direction * stop_dist
                target = entry + direction * TARGET_MULT * stop_dist
                lots = floor_lots(stop_dist)
                side = "LONG" if direction == 1 else "SHORT"
                state["active"] = {"dir": direction, "entry": round(entry, 2),
                                   "stop": round(stop, 2), "target": round(target, 2),
                                   "stop_dist": round(stop_dist, 2),
                                   "entry_time": fmt_dt(t), "bars_held": 0}
                text = (f"🧪 DEMO {side} XAU/USD @ ${entry:,.2f} — retest confirmed.\n"
                        f"Stop ${stop:,.2f} · Target ${target:,.2f} · Size ~{lots} lots "
                        f"(${RISK_USD} risk).")
                maybe_alert(text, t, chat_id, dry_run, now)
                log_event({"type": "entry", "time": fmt_dt(t), "side": side,
                           "entry": round(entry, 2), "stop": round(stop, 2),
                           "target": round(target, 2), "lots": lots,
                           "level": p["level"]})
                state["pending"] = None
            elif touched:
                log_event({"type": "retest_outside_prime", "time": fmt_dt(t),
                           "side": "LONG" if direction == 1 else "SHORT",
                           "level": p["level"]})
                state["pending"] = None
            elif expired:
                log_event({"type": "retest_expired", "time": fmt_dt(t),
                           "side": "LONG" if direction == 1 else "SHORT",
                           "level": p["level"]})
                state["pending"] = None
            state["last_bar"] = fmt_dt(t)
            save_state(state)
            continue

        # 3. No pending/active: check for a fresh breakout close.
        direction = 0
        if row["close"] > row["upper"]:
            direction = 1
        elif row["close"] < row["lower"]:
            direction = -1
        if direction:
            day = t.replace(hour=0, minute=0, second=0, microsecond=0)
            prime_start = day + timedelta(hours=18)
            prime_end = day + timedelta(hours=24)
            first_retest = t + timedelta(minutes=15)
            last_retest = t + timedelta(minutes=15 * RETEST_WINDOW)
            window_reaches_prime = first_retest < prime_end and last_retest >= prime_start
            if not window_reaches_prime:
                state["last_bar"] = fmt_dt(t)
                save_state(state)
                continue
            level = float(row["upper"]) if direction == 1 else float(row["lower"])
            atr = float(row["atr"])
            deadline = t + timedelta(minutes=15 * RETEST_WINDOW)
            side = "LONG" if direction == 1 else "SHORT"
            state["pending"] = {"dir": direction, "level": round(level, 2),
                                "atr": round(atr, 2), "signal_time": fmt_dt(t),
                                "deadline": fmt_dt(deadline)}
            text = (f"👀 DEMO breakout: XAU/USD {side} above ${level:,.2f} (M15). "
                    f"Watching for a retest to ${level:,.2f} within 8 bars.")
            maybe_alert(text, t, chat_id, dry_run, now)
            log_event({"type": "setup", "time": fmt_dt(t), "side": side,
                       "level": round(level, 2), "atr": round(atr, 2)})
        state["last_bar"] = fmt_dt(t)
        save_state(state)

    print(f"processed {len(new_bars)} new bar(s), last {state['last_bar']}")
    return state, len(new_bars)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Exness demo watcher (v13 rule)")
    parser.add_argument("--chat-id",
                        default=os.environ.get("TELEGRAM_CHAT_ID", "7989720061"))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true",
                        help="Run even outside prime hours (first live initialization).")
    parser.add_argument("--digest", action="store_true",
                        help="Morning digest: one detailed demo daily report. "
                             "Runs outside prime hours.")
    args = parser.parse_args(argv)
    now = now_pp()

    if args.digest:
        state = load_state()
        send_alert(demo_digest_text(state), args.chat_id, args.dry_run)
        return 0

    if not args.force:
        minutes = now.hour * 60 + now.minute
        in_window = (17 * 60 + 45) <= minutes or minutes <= 15
        weekday = now.weekday()
        if minutes <= 15 and weekday == 0:
            in_window = False
        if not in_window or weekday == 6:
            print(f"outside prime window ({now}), skipping")
            return 0

    try:
        bars = fetch_candles()
    except Exception as e:
        # Clean failure (no traceback): missing credentials, network
        # down, feed error -- the daemon logs it and keeps running.
        print(f"watcher: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    ind = compute_indicators(bars)
    state = load_state()
    advance_state(ind, state, now, args.chat_id, args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
