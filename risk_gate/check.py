#!/usr/bin/env python3
"""Pre-trade risk gate for XAU/USD on MT5/Exness. Standard library only, no network.

Adapted from trader-risk (github.com/jakeschincariol/trader-skill, MIT):
the stock checks (Alpaca notional orders, US tickers, options, cash buffer,
share counts) are replaced with Naomi's gold rules. The architecture is the
same: a pure check() function, PASS/BLOCK per order with reasons, verdicts
recorded with a fingerprint of the exact order, exit 0 when all pass, 1 when
any is blocked. It never places, edits or approves an order.

    python3 check.py                                            # trader/ files in the goal folder
    python3 check.py --orders trader/orders.json --json
    python3 check.py --orders /tmp/order.json --paper-log files/paper_trades.jsonl --no-write
    python3 check.py --orders trader/orders.json --today-pnl -210 --no-write

Order format (one XAU/USD order, MT5-style):

    {"symbol": "XAUUSD", "side": "buy", "volume": 0.15,
     "entry": 3660.23, "stop": 3653.58, "target": 3673.53,
     "time": "2026-12-01T18:45:00+07:00"}

  volume  lots (1 lot = 100 oz). entry/stop/target in $/oz.
  time    the entry bar, ISO 8601, Asia/Phnom_Penh. Optional, but without
          it the prime-hours check is skipped (warned, not blocked).

What blocks an order:

  format        missing symbol or side, side not buy/sell, volume/entry/
                stop/target missing or not a positive number, unparseable time
  asset         anything but XAUUSD (this gate trades gold only)
  direction     buy needs stop < entry < target; sell needs stop > entry > target
  risk          |entry - stop| x volume x 100 over max_risk_usd ($100)
  stop          stop distance under min_stop_usd ($2/oz)
  reward        |target - entry| under min_rr x stop distance (1:2)
  prime         entry bar outside its strategy session (Prime Mon-Fri
                18:00-23:00, Asia Mon-Fri 07:00-16:00 Phnom Penh;
                order field "strategy", default prime)
  open cap      max_open_positions (3) trades already open, both
                strategies, across days (multi-position since
                2026-12-18, Master B; the open cap stops Friday's
                3 open trades stacking with Monday's 3)
  daily limit   more than max_orders_per_day (3) placed today
  daily loss    today's realised P&L already at or past -max_daily_loss_usd

The paper log (files/paper_trades.jsonl) is the source of truth for the
daily-cap checks when --paper-log is given: today's entry count and
realised P&L (sum of today's exit pnl_usd), both strategies combined.
--today-pnl overrides the log's figure. Open trades (entries with no
later exit, any day) count toward the open cap: at max_open_positions
(3) a new order blocks. A portfolio file's open positions count too
(the larger of the two counts, never summed -- they mirror the same
trades).
"""

import argparse
import datetime
import hashlib
import json
import os
import re
import sys

try:
    from zoneinfo import ZoneInfo
    PHNOM_PENH = ZoneInfo("Asia/Phnom_Penh")
except Exception:  # pragma: no cover - tzdata missing
    PHNOM_PENH = datetime.timezone(datetime.timedelta(hours=7))

DEFAULTS = {
    "symbol": "XAUUSD",
    "fund_usd": 3000,
    "max_risk_usd": 100,
    "min_stop_usd": 2.0,
    "min_rr": 2.0,
    "max_orders_per_day": 3,
    "max_open_positions": 3,
    "max_daily_loss_usd": 300,
    "prime_start": "18:00",
    "prime_end": "23:00",
    "prime_timezone": "Asia/Phnom_Penh",
    "paper": True,
}
ORDER_FIELDS = ("symbol", "side", "volume", "entry", "stop", "target", "time")
CENT = 0.01
RISK_TOLERANCE_USD = 0.50  # rounding on lots/price
RR_TOLERANCE_USD = 0.05    # rounding on the target


class RiskError(Exception):
    pass


def read_json(path, what, required=True):
    if not path or not os.path.exists(path):
        if required:
            raise RiskError("no %s at %s" % (what, path))
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except json.JSONDecodeError as e:
        raise RiskError("%s is not valid JSON: %s" % (path, e))


def fingerprint(order):
    """The exact order that was checked (same idea as trader-broker/ticket.py)."""
    core = {k: order[k] for k in ORDER_FIELDS if k in order and order[k] is not None}
    blob = json.dumps(core, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def money(x):
    return "$" + "{:,.2f}".format(float(x)).replace(".00", "")


def _pct(x):
    x = float(x)
    return str(int(x)) if x == int(x) else ("%.2f" % x)


def _num(x):
    x = float(x)
    return str(int(x)) if x == int(x) else ("%.4f" % x).rstrip("0")


def parse_time(raw):
    """ISO 8601 with T or a space, with or without offset. Naive = Phnom Penh."""
    if raw is None:
        return None
    if isinstance(raw, datetime.datetime):
        dt = raw
    else:
        try:
            dt = datetime.datetime.fromisoformat(str(raw).strip())
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=PHNOM_PENH)
    return dt.astimezone(PHNOM_PENH)


def parse_hhmm(raw):
    try:
        h, m = str(raw).split(":")
        return int(h) * 60 + int(m)
    except (ValueError, AttributeError):
        return None


def paper_log_state(path, today):
    """Read the paper trade log. Returns (open_entry or None, today_pnl_usd,
    entries_today, open_count). An entry is open when no later exit names
    its entry_time (any day -- open trades carry across days)."""
    open_entry = None
    today_pnl = 0.0
    entries_today = 0
    if not path or not os.path.exists(path):
        return open_entry, today_pnl, entries_today, 0
    entries = {}  # (entry_time, strategy) -> entry event
    closed = set()
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            kind = ev.get("type")
            when = parse_time(ev.get("time"))
            # Untagged historical events are Prime. Daily counts and
            # P&L combine both strategies (combined caps); the open
            # check is informational (multi-position).
            strategy = str(ev.get("strategy", "prime"))
            if kind == "entry":
                entries[(str(ev.get("time")), strategy)] = ev
                if when and when.date().isoformat() == today:
                    entries_today += 1
            elif kind == "exit":
                closed.add((str(ev.get("entry_time")), strategy))
                if when and when.date().isoformat() == today:
                    today_pnl += _f(ev.get("pnl_usd")) or 0.0
    open_count = 0
    for key, ev in entries.items():
        if key not in closed:
            open_entry = ev
            open_count += 1
    return open_entry, today_pnl, entries_today, open_count


def placed_today(state, today):
    """Orders recorded as placed today (trader/state/broker.json, same shape
    as the original trader-risk)."""
    out = []
    for rec in (state or {}).get("orders", []):
        if rec.get("status") == "placed" and str(rec.get("date") or str(rec.get("at", ""))[:10]) == today:
            out.append(rec)
    return out


def check(orders, cfg, portfolio=None, state=None, today=None,
          paper_log=None, today_pnl=None):
    """Pure function. Returns {"results": [...], "pass": n, "block": n,
    "warnings": [...], ...}."""
    c = dict(DEFAULTS)
    c.update(cfg or {})
    today = today or datetime.date.today().isoformat()
    prime_start = parse_hhmm(c.get("prime_start"))
    prime_end = parse_hhmm(c.get("prime_end"))
    open_entry, log_pnl, log_entries_today, log_open = paper_log_state(paper_log, today)
    if today_pnl is None:
        today_pnl = log_pnl
    done_today = placed_today(state, today)
    count_today = len(done_today) + log_entries_today
    placed_keys = {(str(r.get("symbol", "")).upper(), r.get("side")) for r in done_today}
    results = []
    warnings = []
    if not c.get("paper", True):
        warnings.append("LIVE account (\"paper\": false): these orders use real money")
    if paper_log and not os.path.exists(paper_log):
        warnings.append("paper log not found at %s: daily-cap checks skipped"
                        % paper_log)
    if open_entry:
        warnings.append("%d trade(s) already open (latest entered %s, %s @ %s)"
                        % (log_open, open_entry.get("time"),
                           open_entry.get("side"),
                           _num(open_entry.get("entry")) if _f(open_entry.get("entry")) else "?"))
    portfolio_open = False
    portfolio_count = 0
    if portfolio:
        for p in portfolio.get("positions", []) or []:
            sym = str(p.get("symbol") or p.get("ticker") or "").upper().replace("/", "")
            if sym and p.get("status", "open") == "open":
                portfolio_open = True
                portfolio_count += 1
                warnings.append("portfolio shows an open %s position" % sym)
    # Open cap counts paper-log opens and portfolio opens as mirrors
    # of the same trades: take the larger, never the sum.
    open_count = max(log_open, portfolio_count)
    seen = set()

    for i, o in enumerate(orders, 1):
        reasons, warns = [], []
        sym = str(o.get("symbol", "")).strip().upper().replace("/", "")
        side = str(o.get("side", "")).strip().lower()
        volume = _f(o.get("volume", o.get("lots")))
        entry = _f(o.get("entry"))
        stop = _f(o.get("stop"))
        target = _f(o.get("target"))
        when = parse_time(o.get("time")) if o.get("time") is not None else None
        risk_usd = None
        stop_dist = None
        reward_dist = None
        if entry is not None and stop is not None:
            stop_dist = abs(entry - stop)
            if volume is not None:
                risk_usd = stop_dist * volume * 100.0  # 1 lot = 100 oz
        if entry is not None and target is not None:
            reward_dist = abs(target - entry)

        # format
        if not sym:
            reasons.append("format: no symbol")
        if side not in ("buy", "sell"):
            reasons.append("format: side must be buy or sell, got %r" % o.get("side"))
        for k in ("volume", "entry", "stop", "target"):
            v = {"volume": volume, "entry": entry, "stop": stop, "target": target}[k]
            if v is None:
                reasons.append("format: %s is missing or not a number" % k)
            elif v <= 0:
                reasons.append("format: %s must be positive, got %r" % (k, o.get(k)))
        if o.get("time") is not None and when is None:
            reasons.append("format: time is not an ISO 8601 datetime, got %r" % o.get("time"))

        # asset: gold only
        if sym and sym != "XAUUSD":
            reasons.append("asset: %s is not XAUUSD; this gate trades gold only" % sym)

        # direction: stop and target on the right sides of the entry
        if entry is not None and stop is not None and target is not None:
            if side == "buy" and not (stop < entry < target):
                reasons.append("direction: a buy needs stop < entry < target, got stop %s, "
                               "entry %s, target %s" % (_num(stop), _num(entry), _num(target)))
            elif side == "sell" and not (stop > entry > target):
                reasons.append("direction: a sell needs stop > entry > target, got stop %s, "
                               "entry %s, target %s" % (_num(stop), _num(entry), _num(target)))

        # risk per trade: $100
        if risk_usd is not None:
            cap = float(c.get("max_risk_usd") or 0)
            if risk_usd > cap + RISK_TOLERANCE_USD:
                reasons.append("risk: %s at risk (stop %s x %s lots), over your %s cap"
                               % (money(risk_usd), _num(stop_dist), _num(volume), money(cap)))

        # stop distance: at least $2/oz
        if stop_dist is not None:
            floor = float(c.get("min_stop_usd") or 0)
            if stop_dist < floor - CENT:
                reasons.append("stop: stop distance %s/oz is under your %s/oz minimum"
                               % (_num(stop_dist), _num(floor)))

        # reward: at least 1:2
        if stop_dist is not None and reward_dist is not None:
            rr = float(c.get("min_rr") or 0)
            if reward_dist < rr * stop_dist - RR_TOLERANCE_USD:
                reasons.append("reward: target is %s away, stop is %s away (%.2fR), "
                               "under your %.1fR minimum"
                               % (_num(reward_dist), _num(stop_dist),
                                  reward_dist / stop_dist if stop_dist else 0, rr))

        # session hours: Mon-Fri. Prime entries 18:00-23:00 Phnom Penh
        # (unchanged); Asia strategy entries 07:00-16:00. The order's
        # "strategy" field selects the window (default prime, so
        # untagged orders keep the original prime-only check).
        if when is not None and prime_start is not None and prime_end is not None:
            strategy = str(o.get("strategy", "prime")).lower()
            if strategy == "asia":
                sess_start, sess_end, sess_name = 7 * 60, 16 * 60, "Asia hours"
                sess_text = "07:00-16:00"
            else:
                sess_start, sess_end, sess_name = prime_start, prime_end, "prime hours"
                sess_text = "%s-%s" % (c.get("prime_start"), c.get("prime_end"))
            if when.weekday() > 4:
                reasons.append("prime: %s is a %s, %s are Mon-Fri"
                               % (when.date().isoformat(), when.strftime("%A"),
                                  sess_name))
            else:
                minutes = when.hour * 60 + when.minute
                # Asia session is [07:00, 16:00): a 16:00 bar is
                # outside. Prime keeps its original inclusive end.
                in_sess = (sess_start <= minutes < sess_end) if strategy == "asia" \
                    else (sess_start <= minutes <= sess_end)
                if not in_sess:
                    reasons.append("prime: entry bar %s is outside %s %s Phnom Penh"
                                   % (when.strftime("%H:%M"), sess_name,
                                      sess_text))
        elif o.get("time") is None:
            warns.append("no time given: prime-hours check skipped")

        # Multi-position (2026-12-18, Master B): same-side repeats
        # are fine; binding limits are the open cap (max 3 open
        # across days) and the daily caps below. Orders passed
        # earlier in this batch count as open too.
        key = (sym, side)
        passed_open = sum(1 for r in results if r["verdict"] == "PASS")
        open_cap = int(c.get("max_open_positions") or 0)
        if open_cap and open_count + passed_open >= open_cap:
            reasons.append("open cap: %d trade(s) already open, your limit is "
                           "%d open at once (~$300 risk)"
                           % (open_count + passed_open, open_cap))

        # daily limit: 3 trades a day
        passed_so_far = sum(1 for r in results if r["verdict"] == "PASS")
        cap_n = int(c.get("max_orders_per_day") or 0)
        if cap_n and count_today + passed_so_far >= cap_n:
            reasons.append("daily limit: %d placed today plus %d passed earlier in this batch, "
                           "your limit is %d a day" % (count_today, passed_so_far, cap_n))

        # daily loss cap: $300
        loss_cap = float(c.get("max_daily_loss_usd") or 0)
        if loss_cap and today_pnl is not None and today_pnl <= -loss_cap:
            reasons.append("daily loss: today is already %s, at your %s daily loss cap"
                           % (money(today_pnl), money(loss_cap)))

        verdict = "BLOCK" if reasons else "PASS"
        seen.add(key)
        results.append({
            "index": i, "symbol": sym, "side": side,
            "amount": ("%s lots @ %s" % (_num(volume), _num(entry))) if volume and entry else None,
            "risk_usd": round(risk_usd, 2) if risk_usd is not None else None,
            "stop_usd": round(stop_dist, 2) if stop_dist is not None else None,
            "reward_r": round(reward_dist / stop_dist, 2) if stop_dist and reward_dist else None,
            "fingerprint": fingerprint(o), "verdict": verdict,
            "reasons": reasons, "warnings": warns,
        })

    fund = float(c.get("fund_usd") or 0)
    return {
        "date": today,
        "paper": bool(c.get("paper", True)),
        "symbol": c.get("symbol", "XAUUSD"),
        "today_pnl_usd": round(today_pnl, 2) if today_pnl is not None else None,
        "trades_today": count_today,
        "open_trade": bool(open_entry or portfolio_open),
        "open_positions": open_count,
        "results": results,
        "pass": sum(1 for r in results if r["verdict"] == "PASS"),
        "block": sum(1 for r in results if r["verdict"] == "BLOCK"),
        "warnings": warnings,
        "risk_per_trade_pct_of_fund": round(100.0 * float(c.get("max_risk_usd") or 0) / fund, 2) if fund else None,
    }


def report(res):
    lines = []
    for w in res["warnings"]:
        lines.append("WARNING: " + w)
    if res["warnings"]:
        lines.append("")
    lines.append("Today %s: realised P&L %s, %d trade(s) placed, %s."
                 % (res["date"],
                    money(res["today_pnl_usd"]) if res["today_pnl_usd"] is not None else "?",
                    res["trades_today"],
                    "a trade is open" if res["open_trade"] else "no trade open"))
    lines.append("")
    for r in res["results"]:
        detail = r["amount"] or ""
        if r["risk_usd"] is not None:
            detail += "  risk %s" % money(r["risk_usd"])
        if r["reward_r"] is not None:
            detail += "  %.2fR" % r["reward_r"]
        lines.append("%-5s #%d %s %s %s" % (r["verdict"], r["index"], r["side"], r["symbol"], detail))
        for x in r["reasons"]:
            lines.append("        - " + x)
        for x in r["warnings"]:
            lines.append("        ~ " + x)
    lines.append("")
    lines.append("%d passed, %d blocked (%s account, $%s risk per trade = %s%% of the $%s fund)."
                 % (res["pass"], res["block"], "paper" if res["paper"] else "LIVE",
                    _num(float(DEFAULTS["max_risk_usd"])),
                    res["risk_per_trade_pct_of_fund"],
                    _num(float(DEFAULTS["fund_usd"]))))
    if res["block"]:
        lines.append("Blocked orders do not go to the broker. Fix the order or your rules, then check again.")
    else:
        lines.append("Every order passed. A PASS is not your yes: say yes for each order before it goes anywhere.")
    lines.append("Education and tooling, not financial advice.")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Check a proposed XAU/USD order against your risk rules.")
    ap.add_argument("--orders", default="trader/orders.json")
    ap.add_argument("--config", default="trader/config.json")
    ap.add_argument("--portfolio", default="trader/portfolio.json",
                    help="live account with open positions; if missing, no open position is assumed")
    ap.add_argument("--prices", default=None, help="unused, kept for parity with trader-risk")
    ap.add_argument("--state", default="trader/state/broker.json", help="what was placed today")
    ap.add_argument("--paper-log", default="files/paper_trades.jsonl",
                    help="paper trade log: source of truth for open trades and today's P&L")
    ap.add_argument("--today-pnl", type=float, default=None,
                    help="today's realised P&L in $ (overrides the paper log)")
    ap.add_argument("--today", help="YYYY-MM-DD (default: today)")
    ap.add_argument("--out", default="trader/state/risk.json", help="where the verdicts are recorded")
    ap.add_argument("--no-write", action="store_true", help="do not record the verdicts")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    try:
        doc = read_json(a.orders, "orders file (write the proposed order to trader/orders.json first)")
        orders = doc.get("orders", doc) if isinstance(doc, dict) else doc
        if not isinstance(orders, list) or not orders:
            raise RiskError("no orders in %s" % a.orders)
        cfg = read_json(a.config, "config", required=False) or {}
        portfolio = read_json(a.portfolio, "portfolio", required=False)
        state = read_json(a.state, "broker state", required=False)
        res = check(orders, cfg, portfolio, state, a.today, a.paper_log, a.today_pnl)
        if not a.no_write:
            d = os.path.dirname(a.out)
            if d:
                os.makedirs(d, exist_ok=True)
            rec = dict(res)
            rec["checked_at"] = datetime.datetime.now().replace(microsecond=0).isoformat()
            rec["orders_file"] = a.orders
            with open(a.out, "w", encoding="utf-8") as fh:
                json.dump(rec, fh, indent=2)
                fh.write("\n")
    except RiskError as e:
        print("check.py: %s" % e, file=sys.stderr)
        return 1
    print(json.dumps(res, indent=2) if a.json else report(res))
    return 1 if res["block"] else 0


if __name__ == "__main__":
    sys.exit(main())
