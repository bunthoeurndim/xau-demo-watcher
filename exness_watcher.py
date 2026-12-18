#!/usr/bin/env python3
"""Demo watcher: XAU/USD M15 breakout on EXNESS candles (v13 rule).

Stdlib-only port of the VM watcher -- no pandas, so the phone build
stays light. Rule logic is IDENTICAL to the original:
  Donchian 30-bar breakout close, wait up to 12 bars for a pullback to
  the breakout level, enter at that bar's close. Stop 1.0x ATR(14),
  target 2.5x stop, NO max hold (20-bar timeout removed
  2026-12-18, Master B decision: exit only on stop/target, plus
  Asia breakeven+lock). $100 risk/trade. Lots floored (never
  rounded up).
  v13 USD-bias filter: entries only WITH the dollar trend (EUR/USD
  daily close vs 10-day MA, prior-day read from the demo account's
  Exness EURUSD D1 feed; longs only when EUR/USD above its MA, shorts
  only when below). Blocked entries are logged and alerted.
  Two parallel strategies (2026-12-11): PRIME entries 18:00-24:00
  Asia/Phnom_Penh (original rule, unchanged, the gate strategy) and
  ASIA entries 07:00-16:00 (same rule, separate tracking, experiment
  that must prove itself). Prime claims breakouts first; multi-
  position entries (2026-12-18, Master B: any eligible setup may
  enter while other trades are open, max 3 entries/day combined,
  $300 realised daily loss cap); every alert/log/journal event is
  strategy-tagged.
  Asia breakeven+lock experiment (2026-12-14, Naomi approved, first
  session 2026-12-15): ASIA only -- when a closed bar's extreme
  reaches +2R, the stop moves to entry +0.2R from the next bar
  (backtest V3 semantics; Asia +45.7R vs +39.6R but IS margin 0.1R
  and the same rule fails Prime, so this is an experiment, not a
  proven improvement). Prime never arms. After a breakeven_lock
  exit the trade is shadow-tracked under the old fixed exit and a
  shadow_exit event logged, so the experiment is judged against
  its own counterfactual on identical entries.
Feeds the demo auto-trader: state in $DATA_DIR/demo_state.json, log in
$DATA_DIR/demo_paper_trades.jsonl. Telegram alerts are tagged DEMO and
sent direct to api.telegram.org (see telegram.py). No Muse helper.
Chart snapshots (2026-12-14, Master B approved): after a setup,
progress, entry, breakeven-lock or exit alert is actually sent, a
15m OANDA:XAUUSD chart PNG from chart-img follows as a Telegram
photo with the event drawn on it (waiting/stop/target lines,
position box, lock/exit order line; NO volume indicator). Session
recaps and the morning digest get a reporting chart with the
session's/day's trades as position boxes (max 3, the free-plan
studies+drawings limit). Visual context only -- OANDA feed, not
Exness; never a signal input. Phone-side so no VM agent wake-up is
spent. Fail-open: no key / cap reached / fetch or send failure
never affects the text alert or trading logic. Key from env
CHART_IMG_API_KEY or $DATA_DIR/.chart_img_key (deployment env is
frozen at creation, so the file is the expected route); phone cap
20/day of the free plan's 50, leaving headroom for on-demand use.

Intelligence (2026-12-10): the watcher also computes the OpenMobius
FVG / order-block / displacement context for each setup and entry
(perception only, never a filter), records every setup/entry/exit/block
in $DATA_DIR/trade_journal.jsonl (the bot's memory, synced to the data
repo), and reads the brain file bot_memory.json at startup (strategy +
lessons; fail-open if missing).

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
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from exness_client import ExnessClient, data_dir, load_credentials  # noqa: E402
from telegram import send_telegram, send_telegram_photo  # noqa: E402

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
COST = 0.30
USD_MA = 10
DEMO_ACCOUNT_ID = "30000281018"

# Two parallel strategies, same v13 rule, different entry sessions
# (2026-12-11, Naomi approved): PRIME is the original rule, behavior
# unchanged, and remains the real-money gate strategy. ASIA runs the
# identical rule in Asia hours for more trades, tracked separately --
# an experiment that must prove itself (backtest +39.6R/150 trades
# but out-of-sample ~breakeven; see bot_memory.json). Prime claims a
# breakout first whenever its retest window can reach prime; Asia
# only claims breakouts Prime did not. Multi-position entries
# (2026-12-18, Master B): any eligible setup may enter while other
# trades are open, subject to combined caps -- max 3 entries/day,
# $300 realised daily loss, and max 3 trades OPEN at once across
# days (open cap added 2026-12-18: the daily cap alone let 3 open
# Friday trades stack with 3 more Monday, ~$600 risk). Caps are
# enforced here and in the gate.
STRATEGIES = {
    "prime": {"tag": "prime", "label": "PRIME", "prefix": "🟢 PRIME · ",
               "start_h": 18, "end_h": 24, "session_name": "prime",
               "window_text": "18:00–24:00"},
    "asia": {"tag": "asia", "label": "ASIA", "prefix": "🟡 ASIA · ",
             "start_h": 7, "end_h": 16, "session_name": "Asia hours",
             "window_text": "07:00–16:00"},
}
STRATEGY_ORDER = ("prime", "asia")  # Prime has claim/entry priority

# Asia-only breakeven+lock experiment (2026-12-14, Naomi approved).
# Backtest V3 semantics (files/backtest_breakeven.py): a closed bar
# whose extreme reaches +2R arms the lock; the moved stop (entry
# +0.2R) is in force from the NEXT bar; on any bar the stop in force
# at bar start is checked first (both-touch = stop first), and
# arming is evaluated only when no exit occurred that bar.
BE_STRATEGY = "asia"
BE_TRIGGER_R = 2.0
BE_LOCK_R = 0.2
MAX_ENTRIES_PER_DAY = 3
MAX_DAILY_LOSS_USD = 300
MAX_OPEN_TRADES = 3  # total open, both strategies, across days


def state_path():
    return data_dir() / "demo_state.json"


def log_path():
    return data_dir() / "demo_paper_trades.jsonl"


def bias_cache_path():
    return data_dir() / "eurusd_bias_cache.json"


def trader_log_path():
    return data_dir() / "auto_trades_demo.jsonl"


def demo_exit_notified(entry_time, strategy):
    """True when the Server Events WS listener already sent the
    instant exit alert for this entry (marker in trader state,
    written by ws_events.py). The paper exit is still logged;
    only its duplicate Telegram text/photo is suppressed.
    Fail-open: any read problem means not notified."""
    return demo_exit_notified_mark(entry_time, strategy) is not None


def _trader_state_mark(key, entry_time, strategy):
    """Marker dict from trader state matching this entry, or None.
    Fail-open: any read problem means no marker."""
    try:
        with open(data_dir() / "trader_state_demo.json") as f:
            tstate = json.load(f) or {}
        # Multi-position (2026-12-18): markers live in a per-trade
        # dict "<key>_marks"; the legacy single "<key>" dict is
        # still honoured so a pre-upgrade marker keeps working.
        candidates = []
        marks = tstate.get(key + "_marks")
        if isinstance(marks, dict):
            candidates.extend(m for m in marks.values()
                              if isinstance(m, dict))
        elif isinstance(marks, list):
            candidates.extend(m for m in marks
                              if isinstance(m, dict))
        legacy = tstate.get(key)
        if isinstance(legacy, dict):
            candidates.append(legacy)
        for mark in candidates:
            if (str(mark.get("entry_time")) == str(entry_time)
                    and str(mark.get("strategy", "prime"))
                    == str(strategy)):
                return mark
    except Exception:
        pass
    return None


def demo_closed_early(entry_time, strategy):
    """Marker when the demo position for this paper trade was
    already closed early (e.g. slippage guard, v1.1.11) while the
    paper trade kept running for the record. Written by
    auto_trader.py into trader state; the paper exit alert must
    then be labelled PAPER ONLY with the demo close time/reason,
    so it never reads as a late Exness stop (2026-12-16 incident:
    guard closed demo 20:30, unlabelled paper stop alert 21:45).
    Returns the marker dict or None."""
    return _trader_state_mark("demo_closed_early", entry_time,
                              strategy)


def demo_exit_notified_mark(entry_time, strategy):
    """WS instant-exit marker dict (at/outcome) or None."""
    return _trader_state_mark("demo_exit_notified", entry_time,
                              strategy)


def _closed_early_note(mark):
    """Simple-words paper-only line for a demo_closed_early mark."""
    try:
        at = f"{parse_dt(mark['at']):%H:%M:%S}"
    except Exception:
        at = "earlier"
    reason = str(mark.get("reason") or "closed early")
    if reason == "slippage_guard":
        slip_r = mark.get("slippage_r")
        detail = (f"slippage guard — fill slipped {slip_r}R, "
                  f"beyond the 0.3R guard" if slip_r is not None
                  else "slippage guard")
    else:
        detail = reason.replace("_", " ")
    return (f"📄 Paper only — demo position already closed {at} "
            f"({detail}). This is the paper record, not a new "
            f"Exness close.")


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
    """M15 bid bars from the demo account's Exness feed, sorted by
    time (Phnom Penh). Window is 120h so Friday bars survive the
    weekend: Donchian(30)/ATR(14) must be defined on Monday morning
    (2026-12-14 bug: 30h window held only Monday bars, every bar had
    no level, Asia ran blind). Falls back to the old 30h/120 fetch if
    the wide fetch fails or returns only stale bars (e.g. an API count
    cap truncating from the start of the window)."""
    creds = load_credentials(creds_path())
    client = ExnessClient(creds=creds)
    for hours, count in ((120, 480), (30, 120)):
        from_dt = (datetime.now(timezone.utc)
                   - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
        status, res = client.get_candles("XAUUSD", timeframe="M15",
                                         price_type="bid", count=count,
                                         from_dt=from_dt)
        if status != 200:
            if hours == 30:
                raise RuntimeError(f"Exness candles failed ({status}): {res}")
            print(f"wide candle fetch failed ({status}), falling back",
                  file=sys.stderr)
            continue
        bars = res.get("candles", [])
        if not bars:
            if hours == 30:
                raise RuntimeError("Exness returned no candles")
            continue
        out = []
        for b in bars:
            out.append({
                "time": parse_dt(b["time"]),
                "open": float(b["open"]), "high": float(b["high"]),
                "low": float(b["low"]), "close": float(b["close"]),
                "volume": float(b["volume"]) if b.get("volume") is not None else 0.0,
            })
        out.sort(key=lambda b: b["time"])
        # Weekend gap Fri close -> Mon open is ~55h; a newest bar older
        # than 60h means truncation, not a closed market.
        if hours == 120 and (now_pp() - out[-1]["time"]) > timedelta(hours=60):
            print("wide candle fetch returned only stale bars, falling back",
                  file=sys.stderr)
            continue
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


# ---------------------------------------------------------------------------
# Intelligent-bot additions (2026-12-10): OpenMobius perception + memory.
# Perception only -- NEVER a filter. The entry rule is unchanged (v13,
# retest-12). The watcher computes the FVG / order-block / displacement
# context for each setup and entry, logs it, puts it in the Telegram
# alert, and records it in the trade journal (DATA_DIR/trade_journal.jsonl)
# so Muse can review it and update the brain file (bot_memory.json).
# Extractor is a stdlib-only port of the v14 backtest port of OpenMobius
# scripts/kb_klines.py (find_fvgs, find_order_blocks, displacement =
# single-candle body / ATR(14); calc_atr already exists here as
# compute_indicators). Per-bar ATR(14) at formation, so no context
# decision uses future data. FVG/OB mitigation is judged as of bar k-1.
# Window is the watcher's ~120 fetched bars (~30h), so only recent
# zones are visible -- older zones are out of scope here.
# ---------------------------------------------------------------------------

def find_fvgs(o, h, l, c, atr, min_size_atr=0.2):
    """3-candle fair value gap. Returns list of dicts: type, top,
    bottom, formed_at (index of the middle candle, i+1). A FVG is
    confirmed once bar i+2 closes, i.e. usable from formed_at+1."""
    out = []
    n = len(o)
    for i in range(n - 2):
        a = atr[i + 1]
        if a is None:
            continue
        min_size = min_size_atr * a
        if h[i] < l[i + 2]:
            top, bot = l[i + 2], h[i]
            if top - bot < min_size:
                continue
            out.append({"type": "bullish_fvg", "top": top, "bottom": bot,
                        "formed_at": i + 1})
        elif l[i] > h[i + 2]:
            top, bot = l[i], h[i + 2]
            if top - bot < min_size:
                continue
            out.append({"type": "bearish_fvg", "top": top, "bottom": bot,
                        "formed_at": i + 1})
    return out


def find_order_blocks(o, h, l, c, atr, disp_mult=1.5):
    """Order block: last opposite candle + displacement >1.5x ATR over
    the next 3 bars. Returns list of dicts: type, top, bottom,
    formed_at (index of the OB candle). Confirmed once bar formed_at+3
    closes."""
    out = []
    n = len(o)
    for i in range(n - 3):
        a = atr[i]
        if a is None:
            continue
        thr = disp_mult * a
        nxt = range(i + 1, i + 4)
        if not c[i] >= o[i]:  # bearish candle -> bullish OB
            move = c[i + 3] - o[i]
            cum_up = sum(max(0.0, c[j] - o[j]) for j in nxt)
            if move > thr and cum_up > thr:
                out.append({"type": "bullish_ob", "top": o[i], "bottom": l[i],
                            "formed_at": i})
        else:  # bullish candle -> bearish OB
            move = o[i] - c[i + 3]
            cum_dn = sum(max(0.0, o[j] - c[j]) for j in nxt)
            if move > thr and cum_dn > thr:
                out.append({"type": "bearish_ob", "top": h[i], "bottom": o[i],
                            "formed_at": i})
    return out


class BarFeatures:
    """FVG / order-block / displacement context over the watcher's
    indicator bars (plain dicts with open/high/low/close/atr).
    Stdlib-only port of the v14 Features class (FVG/OB part)."""

    def __init__(self, bars):
        self.o = [b["open"] for b in bars]
        self.h = [b["high"] for b in bars]
        self.l = [b["low"] for b in bars]
        self.c = [b["close"] for b in bars]
        self.atr = [b.get("atr") for b in bars]
        self.n = len(bars)
        self.fvgs = find_fvgs(self.o, self.h, self.l, self.c, self.atr)
        self.obs = find_order_blocks(self.o, self.h, self.l, self.c, self.atr)

    def _range_min_low(self, a, b):
        if a > b or a >= self.n:
            return float("inf")
        return min(self.l[a:min(b, self.n - 1) + 1])

    def _range_max_high(self, a, b):
        if a > b or a >= self.n:
            return float("-inf")
        return max(self.h[a:min(b, self.n - 1) + 1])

    def touches_fvg(self, k, direction):
        """True if bar k overlaps an unmitigated FVG in the direction.
        Mitigation judged as of bar k-1."""
        lo_k, hi_k = self.l[k], self.h[k]
        want = "bullish_fvg" if direction == 1 else "bearish_fvg"
        for f in self.fvgs:
            if f["type"] != want:
                continue
            if f["formed_at"] + 1 > k:
                continue
            if not (lo_k <= f["top"] and hi_k >= f["bottom"]):
                continue
            if direction == 1:
                if self._range_min_low(f["formed_at"] + 1, k - 1) > f["bottom"]:
                    return True
            else:
                if self._range_max_high(f["formed_at"] + 1, k - 1) < f["top"]:
                    return True
        return False

    def touches_ob(self, k, direction):
        """True if bar k overlaps an active order block in the direction.
        Active = unmitigated as of bar k-1."""
        lo_k, hi_k = self.l[k], self.h[k]
        want = "bullish_ob" if direction == 1 else "bearish_ob"
        for b in self.obs:
            if b["type"] != want:
                continue
            if b["formed_at"] + 3 > k:
                continue
            if not (lo_k <= b["top"] and hi_k >= b["bottom"]):
                continue
            if direction == 1:
                if self._range_min_low(b["formed_at"] + 1, k - 1) > b["bottom"]:
                    return True
            else:
                if self._range_max_high(b["formed_at"] + 1, k - 1) < b["top"]:
                    return True
        return False

    def displacement(self, k):
        """Breakout-bar body as a multiple of ATR(14) (OpenMobius
        find_displacements: body > 2.0x ATR is a displacement candle).
        None when the bar has no ATR yet."""
        a = self.atr[k]
        if a is None or a == 0:
            return None
        return abs(self.c[k] - self.o[k]) / a

    def context(self, k, direction, disp_atr=None):
        """Context dict for bar k: FVG/OB touch at k, displacement.
        disp_atr overrides the displacement (used at entry, where the
        displacement belongs to the earlier breakout bar, stored in
        the pending state)."""
        d = disp_atr if disp_atr is not None else self.displacement(k)
        return {"fvg": self.touches_fvg(k, direction),
                "ob": self.touches_ob(k, direction),
                "disp_atr": round(d, 2) if d is not None else None}


def fmt_context(ctx):
    """Compact context string, e.g. 'FVG:yes OB:no disp:1.2x'."""
    if not ctx:
        return "FVG:n/a OB:n/a disp:n/a"
    fvg = ctx.get("fvg")
    ob = ctx.get("ob")
    disp = ctx.get("disp_atr")
    f = "yes" if fvg is True else ("no" if fvg is False else "n/a")
    o = "yes" if ob is True else ("no" if ob is False else "n/a")
    d = f"{disp:.1f}x" if isinstance(disp, (int, float)) else "n/a"
    return f"FVG:{f} OB:{o} disp:{d}"


def load_bot_memory(path=None):
    """Brain file (bot_memory.json, beside this script): strategy +
    lessons + filters tested + watch notes. Fail-open: a missing or
    invalid file returns {} and the watcher runs without it."""
    p = Path(path) if path else HERE / "bot_memory.json"
    try:
        with open(p) as f:
            m = json.load(f)
        if not isinstance(m, dict):
            raise ValueError("bot_memory.json is not a JSON object")
        return m
    except (OSError, ValueError) as e:
        print(f"bot_memory unavailable ({e}); running without it",
              file=sys.stderr)
        return {}


BOT_MEMORY = load_bot_memory()


def journal_path():
    return data_dir() / "trade_journal.jsonl"


def log_journal(entry):
    """Append one JSON line to the trade journal (the bot's memory:
    every setup, entry, exit and USD-bias block, with FVG/OB/
    displacement context). Append-only; never rewrites history."""
    e = dict(entry)
    e["ts"] = fmt_dt(now_pp())
    if BOT_MEMORY.get("version"):
        e["brain"] = BOT_MEMORY["version"]
    p = journal_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a") as f:
        f.write(json.dumps(e) + "\n")


# ---------------------------------------------------------------------------
# Live candle saving (2026-12-10): the watcher used to fetch ~120 M15
# bars per run, use them in memory, and discard them. Now every fetched
# bar is also appended to $DATA_DIR/xauusd_m15_candles.jsonl (append-only
# JSONL), so the live feed accumulates into a dataset for future
# analysis (re-running backtests on the exact live feed, longer FVG/OB
# windows). Passive side-effect of the fetch -- never a trading
# decision, and never crashes the watcher.
# ---------------------------------------------------------------------------

def candles_path():
    return data_dir() / "xauusd_m15_candles.jsonl"


def _last_saved_bar_time(path):
    """Latest bar time already in the candles file, or None. Reads
    only the file tail (the file grows ~96 bars/day); if the tail is
    corrupt, falls back to a full scan for the max valid time.
    Returns None when the file has no valid bar lines."""
    try:
        size = path.stat().st_size
    except OSError:
        return None
    if size == 0:
        return None
    try:
        with open(path, "rb") as f:
            f.seek(max(0, size - 2048))
            tail = f.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    lines = [ln for ln in tail.splitlines() if ln.strip()]
    for ln in reversed(lines):
        try:
            return parse_dt(json.loads(ln)["time"])
        except (ValueError, KeyError, TypeError):
            continue
    # Tail unreadable: full scan for the max valid bar time.
    try:
        best = None
        with open(path) as f:
            for ln in f:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    t = parse_dt(json.loads(ln)["time"])
                except (ValueError, KeyError, TypeError):
                    continue
                if best is None or t > best:
                    best = t
        return best
    except OSError:
        return None


BAR_MINUTES = 15


def closed_bars(bars, now=None):
    """Bars whose M15 interval has fully ended by `now`
    (bar start + 15min <= now). Timestamp-based, NOT "drop the
    latest bar": the old bars[:-1] convention excluded the
    just-closed bar at every boundary fetch and delayed entries a
    full cycle (+15min after close, proven 2026-12-15). A forming
    bar (close time still in the future) is still excluded, so a
    partial latest bar is never processed early. now=None keeps
    the legacy drop-latest behaviour for callers without a clock."""
    if now is None:
        return bars[:-1]
    return [b for b in bars
            if b["time"] + timedelta(minutes=BAR_MINUTES) <= now]

def save_candles(bars, now=None):
    """Append new CLOSED bars to the live candles dataset. Only bars
    newer than the last saved bar time are appended, so overlapping
    fetches never duplicate. The last fetched bar is still forming,
    so it is NOT saved here -- it is appended on the next run, once
    closed, with its final values (timestamp-based closed_bars():
    bar start + 15min <= now). Returns the number of bars appended
    (0 when there is nothing new or on any failure)."""
    try:
        if not bars:
            return 0
        closed = closed_bars(bars, now)
        if not closed:
            return 0
        p = candles_path()
        last = _last_saved_bar_time(p)
        new = [b for b in closed if last is None or b["time"] > last]
        if not new:
            return 0
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a") as f:
            for b in new:
                f.write(json.dumps({
                    "time": fmt_dt(b["time"]),
                    "open": b["open"], "high": b["high"],
                    "low": b["low"], "close": b["close"],
                    "volume": b.get("volume", 0.0),
                }) + "\n")
        return len(new)
    except Exception as e:
        print(f"candle save failed (non-fatal): {type(e).__name__}: {e}",
              file=sys.stderr)
        return 0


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


# --- Chart snapshots (chart-img -> Telegram photo) -------------------
# After an event text alert/report is actually sent, follow it with
# a 15m chart photo with the event drawn on it (no volume), so
# Master B sees what will happen / what happened. Visual context
# only (OANDA feed); fail-open everywhere; the key value is never
# logged or printed.
CHART_IMG_URL = "https://api.chart-img.com/v2/tradingview/advanced-chart"
CHART_DAILY_CAP = 20  # free plan is 50/day; leave VM headroom
_chart_disabled_logged = False


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # Never follow a redirect with the API key attached.
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused")


def chart_key():
    """chart-img API key: env first, then $DATA_DIR/.chart_img_key
    (Homedroid deployment env is frozen at creation, so the file is
    the expected route). None when absent/empty = feature off."""
    key = os.environ.get("CHART_IMG_API_KEY", "").strip()
    if key:
        return key
    try:
        key = (data_dir() / ".chart_img_key").read_text().strip()
    except OSError:
        return None
    return key or None


def chart_key_present():
    """True when a non-empty chart-img key is configured (env or
    $DATA_DIR/.chart_img_key). Health visibility only: the key
    value is never returned, logged, or included in the payload."""
    try:
        if os.environ.get("CHART_IMG_API_KEY", "").strip():
            return True
    except Exception:
        pass
    try:
        return bool((data_dir() / ".chart_img_key")
                    .read_text().strip())
    except Exception:
        return False


def _chart_counter_path():
    return data_dir() / "chart_snapshots.json"


def _chart_counter_load():
    """Persisted snapshot counter dict; missing/corrupt/non-dict
    fails open to {}."""
    try:
        d = json.loads(_chart_counter_path().read_text())
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _chart_count_today(today):
    """Snapshots fetched on `today` (YYYY-MM-DD, Phnom Penh).
    Corrupt/missing/stale counter fails open to 0."""
    d = _chart_counter_load()
    if d.get("date") == today:
        try:
            return max(int(d.get("count", 0)), 0)
        except Exception:
            return 0
    return 0


def _chart_count_save(today, count, last_snapshot_at=None):
    try:
        p = _chart_counter_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(
            {"date": today, "count": count,
             "last_snapshot_at": last_snapshot_at}))
    except OSError as e:
        print(f"chart counter save failed (non-fatal): {e}",
              file=sys.stderr)


def chart_health(now=None):
    """Chart-snapshot visibility for /health. Cheap and fail-open:
    key presence (never the value), today's count vs the phone
    cap, and the last successful fetch time. Any read failure
    degrades to false/0/null; health itself never breaks."""
    out = {"chart_key_present": False,
           "chart_snapshots_today": 0,
           "chart_snapshots_cap": CHART_DAILY_CAP,
           "chart_last_snapshot_at": None}
    try:
        out["chart_key_present"] = chart_key_present()
    except Exception:
        pass
    try:
        if now is None:
            now = datetime.now(tz=PP)
        today = now.astimezone(PP).strftime("%Y-%m-%d")
        d = _chart_counter_load()
        if d.get("date") == today:
            try:
                out["chart_snapshots_today"] = max(
                    int(d.get("count", 0)), 0)
            except Exception:
                out["chart_snapshots_today"] = 0
        last = d.get("last_snapshot_at")
        if isinstance(last, str) and last.strip():
            out["chart_last_snapshot_at"] = last
    except Exception:
        pass
    return out


# Drawing colours (verified live in the 2026-12-14 samples).
CHART_BLUE = "rgb(41,98,255)"
CHART_RED = "rgb(242,54,69)"
CHART_GREEN = "rgb(8,153,129)"
CHART_ORANGE = "rgb(255,183,77)"
CHART_MAX_DRAWINGS = 3  # free plan: studies + drawings <= 3


def _chart_num(value):
    """Float or None (bool/NaN/inf rejected) for drawing prices."""
    try:
        if isinstance(value, bool):
            return None
        n = float(value)
    except (TypeError, ValueError):
        return None
    return n if math.isfinite(n) else None


def _chart_iso_z(value, fallback=None):
    """ISO8601 UTC 'Z' string for a drawing startDatetime. Accepts
    a datetime or a stored fmt_dt string; falls back to `fallback`
    (same forms), else now-2h. Never raises."""
    for cand in (value, fallback):
        if cand is None:
            continue
        try:
            dt = cand if isinstance(cand, datetime) else parse_dt(cand)
            return dt.astimezone(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%S.000Z")
        except Exception:
            continue
    return (datetime.now(timezone.utc) - timedelta(hours=2)).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z")


def _hline(price, text, color, width=2, style=0):
    return {"name": "Horizontal Line",
            "input": {"price": round(price, 2), "text": text},
            "override": {"lineColor": color, "textColor": color,
                         "lineWidth": width, "lineStyle": style,
                         "fontSize": 13, "fontBold": True,
                         "horzLabelAlign": "left",
                         "showPrice": True}}


def _position_drawing(direction, entry, stop, target, start):
    """Long/Short Position drawing, or None when the levels are
    invalid for the direction (API would 422; caller falls back
    to a plain chart instead)."""
    entry, stop, target = (_chart_num(entry), _chart_num(stop),
                           _chart_num(target))
    if entry is None or stop is None or target is None:
        return None
    if direction == 1 and not stop < entry < target:
        return None
    if direction == -1 and not target < entry < stop:
        return None
    if direction not in (1, -1):
        return None
    return {"name": "Long Position" if direction == 1
            else "Short Position",
            "input": {"startDatetime": _chart_iso_z(start),
                      "entryPrice": round(entry, 2),
                      "targetPrice": round(target, 2),
                      "stopPrice": round(stop, 2)},
            "override": {"showPrice": True, "showStats": True,
                         "showCompact": True, "fontSize": 12}}


def _order_line(price, text, lots, color, bg):
    price = _chart_num(price)
    if price is None:
        return None
    return {"name": "Order Line",
            "input": {"text": text,
                      "quantity": f"{lots} lots",
                      "price": round(price, 2)},
            "override": {"lineColor": color,
                         "bodyTextColor": color,
                         "quantityBackgroundColor": bg,
                         "fontSize": 12}}


def _trade_start(trade):
    """Drawing start for a trade dict: breakout/setup candle when
    stored, else entry time minus 2h."""
    if trade.get("signal_time"):
        return trade["signal_time"]
    entry_time = trade.get("entry_time") or trade.get("time")
    if entry_time:
        try:
            dt = (entry_time if isinstance(entry_time, datetime)
                  else parse_dt(entry_time))
            return dt - timedelta(hours=2)
        except Exception:
            pass
    return None


def _trade_direction(trade):
    d = trade.get("dir")
    if d in (1, -1):
        return d
    side = str(trade.get("side", "")).upper()
    return 1 if side == "LONG" else -1 if side == "SHORT" else None


def _trade_position(trade):
    return _position_drawing(_trade_direction(trade),
                             trade.get("entry"), trade.get("stop"),
                             trade.get("target"),
                             _trade_start(trade))


def setup_drawings(direction, level, atr):
    """Setup chart: bold waiting line + dotted stop/target preview
    (entry assumed at the level; previews are direction-aware)."""
    level, atr = _chart_num(level), _chart_num(atr)
    if level is None or direction not in (1, -1):
        return []
    side = "LONG" if direction == 1 else "SHORT"
    drawings = [_hline(level, f"WAITING - touch to enter {side}",
                       CHART_BLUE, width=3)]
    if atr is not None and atr > 0:
        drawings.append(_hline(level - direction * atr,
                               "stop preview", CHART_RED,
                               width=1, style=1))
        drawings.append(_hline(
            level + direction * TARGET_MULT * atr,
            "target preview 2.5R", CHART_GREEN, width=1, style=1))
    return drawings


def progress_drawings(level):
    level = _chart_num(level)
    if level is None:
        return []
    return [_hline(level,
                   f"WAITING candle {RETEST_WINDOW // 2} "
                   f"of {RETEST_WINDOW}",
                   CHART_BLUE, width=3)]


def entry_drawings(trade):
    pos = _trade_position(trade)
    return [pos] if pos else []


def be_drawings(trade, be_stop, lots):
    """BE-lock chart: original position box + orange LOCK order
    line. The lock stop must NOT be the position stopPrice (it is
    past entry; the API rejects it with 422)."""
    drawings = entry_drawings(trade)
    line = _order_line(be_stop, "LOCK stop +0.2R", lots,
                       CHART_ORANGE, "rgba(255,183,77,1)")
    if line:
        drawings.append(line)
    return drawings[:CHART_MAX_DRAWINGS]


def exit_drawings(trade, outcome, exit_price, net_r, lots):
    """Exit chart: original position box (original stop even for a
    breakeven_lock exit) + EXIT order line, green/red by R sign."""
    drawings = entry_drawings(trade)
    r = _chart_num(net_r) or 0.0
    color = CHART_GREEN if r > 0 else CHART_RED
    bg = ("rgba(8,153,129,1)" if r > 0 else "rgba(242,54,69,1)")
    line = _order_line(exit_price,
                       f"EXIT {outcome} {r:+.2f}R", lots, color, bg)
    if line:
        drawings.append(line)
    return drawings[:CHART_MAX_DRAWINGS]


def trades_drawings(trades, limit=CHART_MAX_DRAWINGS):
    """Position boxes for up to `limit` trades (invalid levels are
    skipped, never sent). No studies, so drawings alone must stay
    within the free-plan limit."""
    out = []
    for trade in trades or []:
        if len(out) >= limit:
            break
        pos = _trade_position(trade)
        if pos:
            out.append(pos)
    return out


def trades_chart_chunks(trades):
    """ALL drawable trades as position boxes, chunked into
    free-plan-sized drawing lists (<=3 per photo). Reporting
    charts send one photo per chunk so no trade is dropped
    (Master B 2026-12-15). Empty when nothing is drawable."""
    boxes = []
    for trade in trades or []:
        pos = _trade_position(trade)
        if pos:
            boxes.append(pos)
    return [boxes[i:i + CHART_MAX_DRAWINGS]
            for i in range(0, len(boxes), CHART_MAX_DRAWINGS)]


def chart_payload(drawings=None):
    """chart-img v2 payload: 15m OANDA:XAUUSD, dark, NO studies
    (Master B removed the volume indicator 2026-12-14). Drawings
    are capped at the free-plan limit; invalid/empty = plain."""
    payload = {"symbol": "OANDA:XAUUSD", "interval": "15m",
               "width": 800, "height": 600, "theme": "dark",
               "timezone": "Asia/Bangkok"}
    drawings = [d for d in (drawings or []) if isinstance(d, dict)]
    if drawings:
        payload["drawings"] = drawings[:CHART_MAX_DRAWINGS]
    return payload


def fetch_chart_png(key, timeout=15, drawings=None):
    """One 15m OANDA:XAUUSD snapshot PNG from chart-img API v2,
    with optional event drawings (no studies/volume).
    Asia/Bangkok timezone (same UTC+7; Phnom_Penh is rejected 422).
    Raises on failure; caller fails open. Key never logged."""
    payload = chart_payload(drawings)
    req = urllib.request.Request(
        CHART_IMG_URL, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json",
                 "x-api-key": key},
        method="POST")
    opener = urllib.request.build_opener(_NoRedirect())
    with opener.open(req, timeout=timeout) as resp:
        body = resp.read()
    if not body.startswith(b"\x89PNG"):
        raise ValueError("chart-img response is not a PNG")
    return body


def maybe_chart_photo(caption, drawings, chat_id, dry_run, now):
    """Best-effort chart photo after its text alert/report was
    sent. Returns True only if the photo was sent. Every failure
    path is silent-but-logged and returns False; trading/alert
    logic is never affected. Counter increments on successful
    fetch only; cap/key/health behavior unchanged."""
    global _chart_disabled_logged
    if dry_run:
        return False
    try:
        key = chart_key()
        if not key:
            if not _chart_disabled_logged:
                print("chart snapshots disabled: no chart-img key "
                      "(env CHART_IMG_API_KEY or "
                      "$DATA_DIR/.chart_img_key)", file=sys.stderr)
                _chart_disabled_logged = True
            return False
        today = now.astimezone(PP).strftime("%Y-%m-%d")
        count = _chart_count_today(today)
        if count >= CHART_DAILY_CAP:
            print(f"chart snapshot skipped: daily cap "
                  f"{CHART_DAILY_CAP} reached", file=sys.stderr)
            return False
        try:
            png = fetch_chart_png(key, timeout=15,
                                  drawings=drawings)
        except urllib.error.HTTPError as e:
            print(f"chart fetch failed: HTTP {e.code}",
                  file=sys.stderr)
            return False
        except Exception as e:
            print(f"chart fetch failed: {type(e).__name__}",
                  file=sys.stderr)
            return False
        # Count only successful fetches (free-plan quota is spent
        # whether or not the Telegram send then succeeds), and
        # stamp the fetch time for /health visibility.
        _chart_count_save(
            today, count + 1,
            last_snapshot_at=now.astimezone(PP).isoformat(
                timespec="seconds"))
        ok = send_telegram_photo(png, caption, chat_id=chat_id,
                                 timeout=15)
        if not ok:
            print("chart photo send failed", file=sys.stderr)
        return ok
    except Exception as e:  # fail-open, always
        print(f"chart snapshot failed (non-fatal): "
              f"{type(e).__name__}", file=sys.stderr)
        return False


def maybe_chart_snapshot(strat, kind, side, summary, bar_time,
                         chat_id, dry_run, now, drawings=None):
    """Event chart photo with the standard strategy-tagged
    caption (setup/progress/entry/BE-lock/exit)."""
    caption = (f"{strat['prefix']}📸 {kind} {side} · {summary} · "
               f"candle {bar_time:%H:%M} · OANDA:XAUUSD 15m")
    return maybe_chart_photo(caption, drawings, chat_id, dry_run,
                             now)


def chart_trades_from_events(events, open_trades=()):
    """Unique trades (entry events, exit-only events with levels,
    still-open actives) as drawing-ready dicts, chronological by
    entry time. Dedupe by entry_time; shadow/be events ignored."""
    trades, seen = [], set()

    def add(trade, entry_time):
        key = str(entry_time) if entry_time else None
        if key is not None:
            if key in seen:
                return
            seen.add(key)
        trades.append(trade)

    for ev in events or []:
        if ev.get("type") == "entry":
            add(dict(ev), ev.get("time"))
        elif ev.get("type") == "exit":
            # Closed in-window but entered before it. Newer logs
            # carry stop/target on the exit event (drawable);
            # older ones still count as a trade in captions even
            # though trades_drawings will skip them.
            add(dict(ev), ev.get("entry_time"))
    for active in open_trades or ():
        if isinstance(active, dict):
            add(dict(active), active.get("entry_time"))

    def sort_key(trade):
        raw = trade.get("entry_time") or trade.get("time")
        try:
            return parse_dt(raw)
        except Exception:
            return datetime.max.replace(tzinfo=PP)

    trades.sort(key=sort_key)
    return trades

def log_event(event):
    p = log_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a") as f:
        f.write(json.dumps(event) + "\n")


def in_session(t, strat):
    """True if bar time t is inside the strategy's entry session."""
    return strat["start_h"] <= t.hour < strat["end_h"]


def window_reaches_session(t, strat):
    """True if a breakout on bar t has a retest touch bar inside the
    strategy's session: some touch bar in [t+15m, t+12 bars] falls in
    [start_h, end_h). For Prime this is exactly the original check
    (first_retest < prime_end and last_retest >= prime_start)."""
    first = t + timedelta(minutes=15)
    last = t + timedelta(minutes=15 * RETEST_WINDOW)
    for offset in (-1, 0, 1):
        day = (t + timedelta(days=offset)).replace(
            hour=0, minute=0, second=0, microsecond=0)
        start = day + timedelta(hours=strat["start_h"])
        end = day + timedelta(hours=strat["end_h"])
        if first < end and last >= start:
            return True
    return False


def empty_state():
    return {"last_bar": None,
            "strategies": {tag: {"pending": None, "active": []}
                           for tag in STRATEGY_ORDER},
            # Shadow counterfactuals (Asia breakeven+lock experiment):
            # trades exited at the lock, still tracked under the old
            # fixed exit until shadow target/stop (no timeout).
            "shadow": []}


def normalize_state(state):
    """Coerce any historical state shape to the current one, in place:
    {last_bar, strategies: {prime: {pending, active: [...]},
                            asia: {pending, active: [...]}},
     shadow: [...]}. "active" is a LIST of open trades (multi-
    position, 2026-12-18); a legacy single dict migrates to a
    one-item list, None to [].
    Old-format {last_bar, pending, active} maps pending/active to
    Prime (Asia empty), so a live Prime pending/active survives the
    redeploy. A pre-experiment state has no "shadow" list and its
    Asia active has no be_armed/be_stop: both migrate to empty /
    not-armed, so a live Asia trade simply starts unarmed. Prime
    slots gain no new fields. Missing/partial/corrupt pieces fail
    open to empty."""
    if not isinstance(state, dict):
        state = {}
    strategies = state.get("strategies")
    if not isinstance(strategies, dict):
        strategies = {}
        # Old format: top-level pending/active belong to Prime.
        strategies["prime"] = {"pending": state.get("pending"),
                               "active": state.get("active")}
    shadow = state.get("shadow")
    if not isinstance(shadow, list):
        shadow = []
    shadow = [s for s in shadow if isinstance(s, dict)]
    out = {}
    for tag in STRATEGY_ORDER:
        s = strategies.get(tag)
        if not isinstance(s, dict):
            s = {}
        pending, active = s.get("pending"), s.get("active")
        if not isinstance(pending, dict):
            pending = None
        if isinstance(active, dict):
            active = [active]
        elif isinstance(active, list):
            active = [a for a in active if isinstance(a, dict)]
        else:
            active = []
        if isinstance(pending, dict):
            pending.setdefault("strategy", tag)
        for trade in active:
            trade.setdefault("strategy", tag)
            trade.setdefault("bars_held", 0)
            if tag == BE_STRATEGY:
                trade.setdefault("be_armed", False)
                trade.setdefault("be_stop", None)
        # Reuse the slot dicts so references held by callers stay live.
        s["pending"], s["active"] = pending, active
        out[tag] = s
    last_bar = state.get("last_bar")
    state.clear()
    state["last_bar"] = last_bar
    state["strategies"] = out
    state["shadow"] = shadow
    return state


def slot_actives(slot):
    """Open trades list for a strategy slot (tolerates legacy
    single-dict / None shapes without mutating)."""
    active = (slot or {}).get("active")
    if isinstance(active, list):
        return [a for a in active if isinstance(a, dict)]
    if isinstance(active, dict):
        return [active]
    return []


def all_actives(state):
    """Every open trade across both strategies."""
    out = []
    for tag in STRATEGY_ORDER:
        out.extend(slot_actives(
            state.get("strategies", {}).get(tag, {})))
    return out


def daily_caps_status(t):
    """(entries_today, realised_pnl_today) from the paper log for
    t's calendar day, both strategies combined. Fail-open: an
    unreadable log counts as 0 / $0 (the trader gate re-checks)."""
    entries, pnl = 0, 0
    try:
        for ev in load_events():
            if ev["_t"].date() != t.date():
                continue
            if ev.get("type") == "entry":
                entries += 1
            elif ev.get("type") == "exit":
                pnl += ev.get("pnl_usd", 0) or 0
    except Exception:
        pass
    return entries, pnl


def load_state():
    p = state_path()
    if p.exists():
        try:
            with open(p) as f:
                return normalize_state(json.load(f))
        except (ValueError, OSError) as e:
            print(f"state file unreadable ({e}); starting fresh",
                  file=sys.stderr)
    return empty_state()


def save_state(state):
    normalize_state(state)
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


def _exit_stats(exits):
    """Running stats over exit events (chronological order assumed)."""
    n = len(exits)
    wins = [e for e in exits if e.get("net_R", 0) > 0]
    tot_r = sum(e.get("net_R", 0) for e in exits)
    tot_usd = sum(e.get("pnl_usd", 0) for e in exits)
    gross_win = sum(e.get("net_R", 0) for e in wins)
    gross_loss = sum(-e.get("net_R", 0) for e in exits
                     if e.get("net_R", 0) <= 0)
    cum = peak = dd = 0.0
    for e in exits:
        cum += e.get("net_R", 0)
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    streak, streak_dir = 0, None
    for e in reversed(exits):
        d = "W" if e.get("net_R", 0) > 0 else "L"
        if streak_dir is None:
            streak_dir, streak = d, 1
        elif d == streak_dir:
            streak += 1
        else:
            break
    return {
        "n": n, "wins": len(wins),
        "win_pct": round(100 * len(wins) / n) if n else 0,
        "tot_r": tot_r, "tot_usd": tot_usd,
        "exp_r": round(tot_r / n, 2) if n else 0.0,
        "pf": round(gross_win / gross_loss, 2) if gross_loss else None,
        "dd": round(dd, 1), "streak": streak, "streak_dir": streak_dir,
    }


def demo_digest_text(state):
    """One detailed, readable daily report for the DEMO account.
    Prime and Asia last sessions are reported separately (untagged
    historical events are Prime), plus combined totals. The
    real-money gate and backtest comparison stay Prime-only: Prime
    is the gate strategy, Asia is a separately tracked experiment."""
    normalize_state(state)
    now = now_pp()
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday = today - timedelta(days=1)
    events = load_events()
    for e in events:
        e.setdefault("strategy", "prime")  # untagged history = Prime

    # Last-session windows: Prime setups form from 15:00, exits can
    # run to ~04:45; Asia setups form from 04:00, exits to ~20:45.
    windows = {
        "prime": (yesterday + timedelta(hours=15),
                  today + timedelta(hours=5)),
        "asia": (yesterday + timedelta(hours=4),
                 yesterday + timedelta(hours=21)),
    }
    session = {}
    for tag in STRATEGY_ORDER:
        lo, hi = windows[tag]
        session[tag] = [e for e in events
                        if e["strategy"] == tag and lo <= e["_t"] < hi]

    balance = equity = None
    try:
        creds = load_credentials(creds_path())
        client = ExnessClient(creds=creds)
        s, snap = client.get_snapshot()
        if s == 200:
            st = snap.get("account_state", {})
            balance = float(st.get("balance", 0))
            equity = float(st.get("equity", 0))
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

    def session_lines(tag, title):
        day = session[tag]
        setups = [e for e in day if e.get("type") == "setup"]
        entries = [e for e in day if e.get("type") == "entry"]
        exits = [e for e in day if e.get("type") == "exit"]
        day_r = sum(e.get("net_R", 0) for e in exits)
        day_usd = sum(e.get("pnl_usd", 0) for e in exits)
        out = [title]
        out.append("Setups (%d): %s" % (len(setups), " · ".join(
            f"{e['side']} ${e['level']:,.2f} {hhmm(e['_t'])}"
            for e in setups) or "—"))
        out.append("Entries (%d): %s" % (len(entries), " · ".join(
            f"{e['side']} ${e['entry']:,.2f} {hhmm(e['_t'])}"
            for e in entries) or "—"))
        if exits:
            parts = []
            for e in exits:
                icon = {"target": "🎯", "stop": "🛑",
                        "breakeven_lock": "🔒"}.get(e["outcome"], "⏱️")
                paper = (" 📄paper-only (demo closed early)"
                         if e.get("paper_only") else "")
                parts.append(f"{icon} {e['side']} {e['outcome']} {e['net_R']:+.2f}R ({e['pnl_usd']:+d}$) {hhmm(e['_t'])}{paper}")
            out.append("Exits (%d): %s" % (len(exits), " · ".join(parts)))
        else:
            out.append("Exits (0)")
        blocked = [e for e in day if e.get("type") == "blocked"
                   and e.get("reason", "usd_bias") == "usd_bias"]
        if blocked:
            out.append("Blocked by USD bias (%d): %s" % (len(blocked), " · ".join(
                f"{e['side']} ${e['entry']:,.2f} {hhmm(e['_t'])}" for e in blocked)))
        slot_blocked = [e for e in day if e.get("type") == "blocked"
                        and e.get("reason") == "slot_occupied"]
        if slot_blocked:
            out.append("Blocked, other position open (%d): %s" % (
                len(slot_blocked), " · ".join(
                    f"{e['side']} ${e['entry']:,.2f} {hhmm(e['_t'])}"
                    for e in slot_blocked)))
        out.append(f"Session net: {day_r:+.2f}R ({day_usd:+d}$)")
        return out, day_r, day_usd

    L = [f"📋 Demo daily — {yesterday.strftime('%a %b %d')}"]
    if balance is not None:
        unreal = equity - balance
        L.append(f"💰 Balance ${balance:,.2f} · Equity ${equity:,.2f} "
                 f"(unrealized {unreal:+.2f}$)")
    else:
        L.append("💰 Balance: n/a (snapshot failed)")
    open_lines = []
    for tag in STRATEGY_ORDER:
        for active in slot_actives(state["strategies"][tag]):
            side = "LONG" if active["dir"] == 1 else "SHORT"
            eff_stop = (active.get("be_stop")
                        if active.get("be_armed") and active.get("be_stop")
                        else active["stop"])
            lock_note = " · 🔒 lock armed" if active.get("be_armed") else ""
            if demo_closed_early(active.get("entry_time"), tag):
                lock_note += " · 📄 paper-only (demo closed early)"
            open_lines.append(
                f"{STRATEGIES[tag]['prefix']}{side} "
                f"{str(active.get('entry_time', ''))[11:16]} "
                f"${active['entry']:,.2f} "
                f"(SL ${eff_stop:,.2f} · TP ${active['target']:,.2f} · "
                f"{active.get('bars_held', 0)} bars held{lock_note})")
    L.append("📌 Open: " + (" · ".join(open_lines) if open_lines else "none"))
    L.append("")
    prime_lines, prime_r, prime_usd = session_lines(
        "prime", f"🟢 PRIME last session ({yesterday.strftime('%a %b %d')} evening)")
    L += prime_lines
    L.append("")
    asia_lines, asia_r, asia_usd = session_lines(
        "asia", f"🟡 ASIA last session ({yesterday.strftime('%a %b %d')} daytime)")
    L += asia_lines
    L.append(f"Combined last sessions: {prime_r + asia_r:+.2f}R "
             f"({prime_usd + asia_usd:+d}$)")
    L.append("")

    stats = {}
    for tag in STRATEGY_ORDER:
        stats[tag] = _exit_stats(
            [e for e in events if e.get("type") == "exit"
             and e["strategy"] == tag])
    stats["combined"] = _exit_stats(
        [e for e in events if e.get("type") == "exit"])
    L.append("Running (demo, separate tracking)")
    for key, label in (("prime", "🟢 PRIME"), ("asia", "🟡 ASIA"),
                       ("combined", "Combined")):
        s = stats[key]
        L.append(f"• {label}: {s['n']} trades · {s['wins']} wins "
                 f"({s['win_pct']}%) · {s['tot_r']:+.2f}R ({s['tot_usd']:+d}$) · "
                 f"exp {s['exp_r']:+.2f}R · PF "
                 f"{s['pf'] if s['pf'] is not None else '—'} · "
                 f"max DD {s['dd']:.1f}R")
    prime = stats["prime"]
    if prime["n"]:
        L.append(f"• PRIME streak: {prime['streak']} "
                 f"{('wins' if prime['streak_dir'] == 'W' else 'losses')} in a row")
    L.append("")
    L.append(f"vs backtest v13 PRIME ({BACKTEST['trades']} trades)")
    n, exp_r, pf, win_pct, dd = (prime["n"], prime["exp_r"], prime["pf"],
                                 prime["win_pct"], prime["dd"])
    if n:
        L.append(f"• Expectancy {exp_r:+.2f}R vs +{BACKTEST['expectancy_R']:.2f}R "
                 f"{'✓' if exp_r >= BACKTEST['expectancy_R'] else ('~' if exp_r > 0 else '✗')}")
        L.append(f"• Win {win_pct}% vs {BACKTEST['win_rate_pct']:.0f}% · "
                 f"PF {pf if pf is not None else '—'} vs {BACKTEST['profit_factor']}")
    else:
        L.append("• No Prime demo trades yet — comparison starts with the first trade.")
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
    L.append(f"🎯 Target for real money (PRIME): {passed}/{len(checks)} checks passed")
    for label, ok in checks:
        L.append(f"  {'✓' if ok else '·'} {label}")
    if passed == len(checks):
        L.append("Status: TARGET MET — ready for tiny real trades (0.01 lots first).")
    else:
        left = TARGET["min_trades"] - n
        L.append(f"Status: not yet — {max(left, 0)} more Prime trades to the sample size.")
    return "\n".join(L)



def demo_digest_charts(state, now=None):
    """[(caption, drawings)] for the morning-digest reporting
    charts: ALL previous day's Prime+Asia trades as position
    boxes, chunked 3 per photo (free-plan drawing limit) so no
    trade is dropped; one plain chart when no trades. Same
    last-session windows as demo_digest_text. Fail-open."""
    try:
        normalize_state(state)
        now = now or now_pp()
        today = now.replace(hour=0, minute=0, second=0,
                            microsecond=0)
        yesterday = today - timedelta(days=1)
        windows = {
            "prime": (yesterday + timedelta(hours=15),
                      today + timedelta(hours=5)),
            "asia": (yesterday + timedelta(hours=4),
                     yesterday + timedelta(hours=21)),
        }
        events, per_tag = [], {}
        for tag in STRATEGY_ORDER:
            per_tag[tag] = {"trades": 0, "net_r": 0.0}
        for ev in load_events():
            tag = str(ev.get("strategy", "prime"))
            lo_hi = windows.get(tag)
            if not lo_hi:
                continue
            lo, hi = lo_hi
            if lo <= ev["_t"] < hi:
                events.append(ev)
        open_trades = []
        for tag in STRATEGY_ORDER:
            for active in slot_actives(state["strategies"][tag]):
                try:
                    entered = parse_dt(active["entry_time"])
                except Exception:
                    continue
                lo, hi = windows[tag]
                if lo <= entered < hi:
                    open_trades.append(active)
        trades = chart_trades_from_events(events, open_trades)
        for ev in events:
            if ev.get("type") == "exit":
                tag = str(ev.get("strategy", "prime"))
                per_tag[tag]["net_r"] += ev.get("net_R", 0) or 0
        for trade in trades:
            tag = str(trade.get("strategy", "prime"))
            if tag in per_tag:
                per_tag[tag]["trades"] += 1
        net_r = sum(v["net_r"] for v in per_tag.values())
        paper_n = sum(1 for ev in events
                      if ev.get("type") == "exit"
                      and ev.get("paper_only"))
        base = (f"📋 📸 DIGEST {yesterday:%a %b} {yesterday.day} · "
                f"🟢 PRIME {per_tag['prime']['trades']} trades "
                f"{per_tag['prime']['net_r']:+.2f}R + "
                f"🟡 ASIA {per_tag['asia']['trades']} trades "
                f"{per_tag['asia']['net_r']:+.2f}R · "
                f"combined net {net_r:+.2f}R"
                + (f" · 📄 {paper_n} paper-only" if paper_n else ""))
        if not trades:
            return [(base + " · quiet day · OANDA:XAUUSD 15m", [])]
        chunks = trades_chart_chunks(trades)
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
        return [("📋 📸 DIGEST · OANDA:XAUUSD 15m", [])]


def demo_digest_chart(state, now=None):
    """First digest chart (compat wrapper)."""
    return demo_digest_charts(state, now=now)[0]


def _alert(strat, text, bar_time, chat_id, dry_run, now):
    """Strategy-tagged alert; body/structure unchanged from 885d668."""
    return maybe_alert(strat["prefix"] + text, bar_time, chat_id,
                       dry_run, now)


def _log_shadow_exit(shadow, t, outcome, exit_price):
    """Log the counterfactual result of a breakeven_lock trade under
    the old fixed exit. Demo log + journal only -- never Telegram,
    never counted as a trade (type is shadow_exit, not exit)."""
    direction = shadow["dir"]
    gross_r = direction * (exit_price - shadow["entry"]) / shadow["stop_dist"]
    net_r = gross_r - COST / shadow["stop_dist"]
    pnl = round(net_r * RISK_USD)
    side = "LONG" if direction == 1 else "SHORT"
    event = {"type": "shadow_exit", "strategy": BE_STRATEGY,
             "time": fmt_dt(t), "side": side, "outcome": outcome,
             "exit_price": round(exit_price, 2),
             "net_R": round(net_r, 2), "pnl_usd": pnl,
             "entry": shadow["entry"],
             "entry_time": shadow["entry_time"]}
    log_event(event)
    log_journal({**event, "ctx": shadow.get("ctx")})


def _check_shadows(state, row):
    """Advance Asia shadow counterfactuals one bar: original stop
    and 2.5R target, NO timeout (mirrors the current rule without
    the lock; 20-bar timeout removed 2026-12-18), stop first
    on a both-touch bar (baseline semantics). Shadows never affect
    the slot, caps, pending/active, or Telegram. Called BEFORE the
    exit checks so a shadow spawned by this bar's breakeven_lock
    exit is first evaluated on the NEXT bar."""
    shadows = state.get("shadow") or []
    if not shadows:
        return
    t = row["time"]
    remaining = []
    for sh in shadows:
        direction = sh["dir"]
        sh["bars_held"] = sh.get("bars_held", 0) + 1
        hit_stop = (row["low"] <= sh["stop"]) if direction == 1 \
            else (row["high"] >= sh["stop"])
        hit_tgt = (row["high"] >= sh["target"]) if direction == 1 \
            else (row["low"] <= sh["target"])
        if hit_stop:
            _log_shadow_exit(sh, t, "stop", sh["stop"])
        elif hit_tgt:
            _log_shadow_exit(sh, t, "target", sh["target"])
        else:
            remaining.append(sh)
    state["shadow"] = remaining


def _check_exit(tag, strat, slot, row, chat_id, dry_run, now, state=None):
    """Exit checks for ALL of one strategy's open trades on this
    bar (multi-position, 2026-12-18). Each trade is independent:
    its own stop/target, Asia BE+lock arming per trade."""
    for a in list(slot_actives(slot)):
        _check_one_exit(tag, strat, slot, a, row, chat_id,
                        dry_run, now, state=state)


def _check_one_exit(tag, strat, slot, a, row, chat_id, dry_run,
                    now, state=None):
    """Exit check for ONE open trade on this bar.
    Asia only: breakeven+lock experiment -- exit checks use the stop
    in force at bar start (the lock stop once armed, effective from
    the bar after arming); arming (+2R wick) is evaluated only when
    no exit occurred this bar. Prime path is unchanged."""
    t = row["time"]
    direction = a["dir"]
    armed = bool(tag == BE_STRATEGY and a.get("be_armed")
                 and a.get("be_stop") is not None)
    stop = a["be_stop"] if armed else a["stop"]
    target = a["target"]
    hit_stop = (row["low"] <= stop) if direction == 1 else (row["high"] >= stop)
    hit_tgt = (row["high"] >= target) if direction == 1 else (row["low"] <= target)
    a["bars_held"] += 1
    outcome = None
    exit_price = None
    if hit_stop and hit_tgt:
        outcome = "breakeven_lock" if armed else "stop"
        exit_price = stop
    elif hit_stop:
        outcome = "breakeven_lock" if armed else "stop"
        exit_price = stop
    elif hit_tgt:
        outcome, exit_price = "target", target
    if not outcome:
        # No exit: Asia breakeven+lock arming (wick reaches +2R).
        if tag == BE_STRATEGY and not a.get("be_armed"):
            trigger = a["entry"] + direction * BE_TRIGGER_R * a["stop_dist"]
            reached = (row["high"] >= trigger) if direction == 1 \
                else (row["low"] <= trigger)
            if reached:
                be_stop = round(a["entry"]
                                + direction * BE_LOCK_R * a["stop_dist"], 2)
                a["be_armed"] = True
                a["be_stop"] = be_stop
                side = "LONG" if direction == 1 else "SHORT"
                early = demo_closed_early(a["entry_time"], tag)
                sent = _alert(strat,
                       f"🔒 Breakeven+lock armed — {side} "
                       f"({'PAPER ONLY' if early else 'DEMO'})\n"
                       f"Price reached +2R on the {t:%H:%M} candle "
                       f"(entry ${a['entry']:,.2f})\n"
                       f"Stop moves to ${be_stop:,.2f} from the next "
                       f"candle · target unchanged ${target:,.2f}\n"
                       f"Worst case is now a small locked profit "
                       f"instead of a loss."
                       + (f"\n{_closed_early_note(early)}"
                          if early else ""),
                       t, chat_id, dry_run, now)
                if sent:
                    maybe_chart_snapshot(
                        strat, "LOCK", side,
                        f"stop ${be_stop:,.2f}", t, chat_id,
                        dry_run, now,
                        drawings=be_drawings(
                            a, be_stop,
                            a.get("lots") or floor_lots(
                                a["stop_dist"])))
                event = {"type": "be_armed", "strategy": tag,
                         "time": fmt_dt(t), "side": side,
                         "entry": a["entry"],
                         "entry_time": a["entry_time"],
                         "be_stop": be_stop, "target": target,
                         "trigger_time": fmt_dt(t)}
                log_event(event)
                log_journal({**event, "ctx": a.get("ctx")})
        return
    gross_r = direction * (exit_price - a["entry"]) / a["stop_dist"]
    net_r = gross_r - COST / a["stop_dist"]
    pnl = round(net_r * RISK_USD)
    side = "LONG" if direction == 1 else "SHORT"
    icon = {"target": "🎯", "stop": "🛑",
            "breakeven_lock": "🔒"}[outcome]
    reason = {"target": "target hit", "stop": "stop hit",
              "breakeven_lock":
              "locked profit exit (breakeven+lock)"}[outcome]
    # Paper-only labelling (v1.1.11): demo already closed early
    # (slippage guard) while paper ran on -> say so loudly, with
    # the demo close time/reason. WS-notified exits keep the
    # existing dedupe (instant alert already covered the real
    # close; no duplicate), but the log records the marker.
    early = demo_closed_early(a["entry_time"], tag)
    ws_mark = demo_exit_notified_mark(a["entry_time"], tag)
    text = (f"{icon} EXIT — {side} closed "
            f"({'PAPER ONLY' if early else 'DEMO'})\n"
            f"Reason: {reason} on the {t:%H:%M} candle\n"
            f"Exit price: ${exit_price:,.2f} · "
            f"entry was ${a['entry']:,.2f}\n"
            f"Result: {net_r:+.2f}R ({pnl:+d}$) · "
            f"{a['bars_held']} candles held."
            + (f"\n{_closed_early_note(early)}" if early else ""))
    if ws_mark and not early:
        # WS instant alert already covered this exit; paper exit
        # below is still logged, no duplicate text/photo.
        print(f"[exit {tag} {outcome}] instant WS alert already "
              f"sent; paper record only")
    elif _alert(strat, text, t, chat_id, dry_run, now):
        maybe_chart_snapshot(
            strat, "EXIT", side,
            f"{outcome} {net_r:+.2f}R"
            + (" · 📄 paper-only" if early else ""),
            t, chat_id, dry_run, now,
            drawings=exit_drawings(
                a, outcome, exit_price, net_r,
                a.get("lots") or floor_lots(a["stop_dist"])))
    # stop/target/lots/signal_time ride along so recap/digest
    # charts can draw a trade that closed in their window but
    # was entered before it. demo_closed_early/paper_only ride
    # along so recap/digest lines can label the trade paper-only
    # after the trader-state marker has moved on.
    exit_event = {"type": "exit", "strategy": tag, "time": fmt_dt(t),
               "side": side, "outcome": outcome,
               "exit_price": round(exit_price, 2),
               "net_R": round(net_r, 2), "pnl_usd": pnl,
               "entry": a["entry"], "entry_time": a["entry_time"],
               "stop": a["stop"], "target": a["target"],
               "lots": a.get("lots") or floor_lots(a["stop_dist"]),
               "signal_time": a.get("signal_time")}
    if early:
        exit_event["paper_only"] = True
        exit_event["demo_closed_early"] = {
            "at": early.get("at"), "reason": early.get("reason"),
            "slippage_r": early.get("slippage_r")}
    if ws_mark:
        exit_event["demo_exit_notified"] = {
            "at": ws_mark.get("at"),
            "outcome": ws_mark.get("outcome"),
            "via": ws_mark.get("via")}
    log_event(exit_event)
    log_journal({**{k: exit_event[k] for k in
                    ("type", "strategy", "time", "side", "outcome",
                     "exit_price", "net_R", "pnl_usd", "entry",
                     "entry_time")},
                 **({"paper_only": True,
                     "demo_closed_early":
                         exit_event["demo_closed_early"]}
                    if early else {}),
                 "ctx": a.get("ctx")})
    if isinstance(slot.get("active"), list) and a in slot["active"]:
        slot["active"].remove(a)
    elif slot.get("active") is a:
        slot["active"] = []
    if outcome == "breakeven_lock" and state is not None:
        # Shadow counterfactual: what the old fixed exit would have
        # done on the same entry. Tracked in state (survives
        # restarts/redeploys), judged at experiment review.
        shadow = {"strategy": tag, "dir": direction,
                  "entry": a["entry"], "stop": a["stop"],
                  "target": a["target"], "stop_dist": a["stop_dist"],
                  "entry_time": a["entry_time"],
                  "bars_held": a["bars_held"], "ctx": a.get("ctx")}
        state.setdefault("shadow", []).append(shadow)


def _resolve_pending(tag, strat, slot, state, row, k, feats,
                     chat_id, dry_run, now, live_batch=False):
    """Retest resolution for one strategy's pending setup on this bar:
    entry, no-trade (outside session / stop too small / dollar filter
    / open+daily caps), expiry, or mid-window progress note.
    Multi-position (2026-12-18): entry blocks only at the caps."""
    p = slot.get("pending")
    if not p:
        return
    t = row["time"]
    direction = p["dir"]
    side = "LONG" if direction == 1 else "SHORT"
    # Candle position in the retest window (1 = first candle after
    # the breakout), for chart-comparable alerts.
    candle_no = int((t - parse_dt(p["signal_time"])).total_seconds() // 900)
    touched = (row["low"] <= p["level"]) if direction == 1 else (row["high"] >= p["level"])
    expired = t > parse_dt(p["deadline"])
    if touched and live_batch and (now - t) > timedelta(hours=1):
        # Retest touched on a backlog bar during catch-up: the entry
        # price is history, not tradeable now. Skip honestly instead
        # of creating a retroactive paper trade / stale demo order.
        log_event({"type": "skipped", "strategy": tag,
                   "time": fmt_dt(t), "side": side,
                   "reason": "catch_up", "level": p["level"]})
        _alert(strat,
               f"⛔ NO TRADE — {side} skipped (DEMO)\n"
               f"Touched ${p['level']:,.2f} on the {t:%H:%M} candle "
               f"(candle {candle_no} of {RETEST_WINDOW})\n"
               f"Reason: found in catch-up after a gap; entry price "
               f"is no longer live.",
               t, chat_id, dry_run, now)
        slot["pending"] = None
        return
    if touched and in_session(t, strat):
        entry = float(row["close"])
        stop_dist = p["atr"]
        if stop_dist < 2.0:
            log_event({"type": "stop_too_small", "strategy": tag,
                       "time": fmt_dt(t), "side": side,
                       "level": p["level"], "atr": stop_dist})
            _alert(strat,
                   f"⛔ NO TRADE — {side} skipped (DEMO)\n"
                   f"Touched ${p['level']:,.2f} on the {t:%H:%M} candle "
                   f"(candle {candle_no} of {RETEST_WINDOW})\n"
                   f"Reason: stop too small (ATR ${stop_dist:,.2f} < $2).",
                   t, chat_id, dry_run, now)
            slot["pending"] = None
            return
        bias, _info = usd_bias()
        if bias != 0 and bias != direction:
            log_event({"type": "blocked", "strategy": tag,
                       "time": fmt_dt(t), "side": side,
                       "reason": "usd_bias",
                       "entry": round(entry, 2), "level": p["level"]})
            ctx = feats.context(k, direction, disp_atr=p.get("disp_atr"))
            log_journal({"type": "block", "strategy": tag,
                         "time": fmt_dt(t), "side": side,
                         "reason": "usd_bias",
                         "entry": round(entry, 2), "level": p["level"],
                         "ctx": ctx})
            _alert(strat,
                   f"⛔ NO TRADE — {side} blocked (DEMO)\n"
                   f"Touched ${p['level']:,.2f} on the {t:%H:%M} candle "
                   f"(candle {candle_no} of {RETEST_WINDOW})\n"
                   f"Reason: dollar filter — dollar "
                   f"{'strengthening, longs off' if direction == 1 else 'weakening, shorts off'} today.",
                   t, chat_id, dry_run, now)
            slot["pending"] = None
            return
        # Multi-position (2026-12-18, Master B): open trades do not
        # block an eligible entry until the caps bind: max 3 trades
        # OPEN at once (both strategies, across days -- checked
        # first, it is the stacking guard), max 3 entries per
        # calendar day, $300 realised daily loss (paper log; gate
        # re-checks for demo). Claim/pending were never blocked;
        # only the entry is, and the pending then expires naturally
        # (cleared here like the other cap blocks).
        entries_today, pnl_today = daily_caps_status(t)
        open_count = len(all_actives(state))
        cap_reason = None
        if open_count >= MAX_OPEN_TRADES:
            cap_reason = ("open_cap",
                          f"open cap — already {open_count} trades "
                          f"open (max {MAX_OPEN_TRADES} open, "
                          f"~$300 risk)")
        elif entries_today >= MAX_ENTRIES_PER_DAY:
            cap_reason = ("daily_cap",
                          f"daily cap — already {entries_today} "
                          f"trades today (max "
                          f"{MAX_ENTRIES_PER_DAY}/day)")
        elif pnl_today <= -MAX_DAILY_LOSS_USD:
            cap_reason = ("daily_loss_cap",
                          f"daily loss cap — today is already "
                          f"${pnl_today:+,d} (cap "
                          f"-${MAX_DAILY_LOSS_USD})")
        if cap_reason:
            reason, reason_text = cap_reason
            log_event({"type": "blocked", "strategy": tag,
                       "time": fmt_dt(t), "side": side,
                       "reason": reason,
                       "entry": round(entry, 2), "level": p["level"]})
            ctx = feats.context(k, direction, disp_atr=p.get("disp_atr"))
            log_journal({"type": "block", "strategy": tag,
                         "time": fmt_dt(t), "side": side,
                         "reason": reason,
                         "entry": round(entry, 2), "level": p["level"],
                         "ctx": ctx})
            _alert(strat,
                   f"⛔ NO TRADE — {side} blocked (DEMO)\n"
                   f"Touched ${p['level']:,.2f} on the {t:%H:%M} candle "
                   f"(candle {candle_no} of {RETEST_WINDOW})\n"
                   f"Reason: {reason_text}.",
                   t, chat_id, dry_run, now)
            slot["pending"] = None
            return
        stop = entry - direction * stop_dist
        target = entry + direction * TARGET_MULT * stop_dist
        lots = floor_lots(stop_dist)
        # Perception only: FVG/OB touch at the retest bar, displacement
        # from the breakout bar (stored in pending).
        ctx = feats.context(k, direction, disp_atr=p.get("disp_atr"))
        new_trade = {"dir": direction, "strategy": tag,
                          "entry": round(entry, 2),
                          "stop": round(stop, 2),
                          "target": round(target, 2),
                          "stop_dist": round(stop_dist, 2),
                          "entry_time": fmt_dt(t), "bars_held": 0,
                          "lots": lots,
                          "signal_time": p.get("signal_time"),
                          "ctx": ctx}
        if tag == BE_STRATEGY:
            # Asia breakeven+lock experiment state (Prime active
            # dicts gain no new fields).
            new_trade["be_armed"] = False
            new_trade["be_stop"] = None
        if not isinstance(slot.get("active"), list):
            slot["active"] = slot_actives(slot)
        slot["active"].append(new_trade)
        text = (f"🧪 ENTRY — {side} (DEMO)\n"
                f"Touched ${p['level']:,.2f} on the {t:%H:%M} candle "
                f"(candle {candle_no} of {RETEST_WINDOW})\n"
                f"Entry price: ${entry:,.2f} (that candle's close)\n"
                f"Stop ${stop:,.2f} · Target ${target:,.2f} · "
                f"Size ~{lots} lots (${RISK_USD} risk)\n"
                f"No time limit · exit on stop/target · "
                f"open trades now: {len(all_actives(state))} "
                f"of {MAX_OPEN_TRADES} max "
                f"(trade {entries_today + 1} of "
                f"{MAX_ENTRIES_PER_DAY} today)"
                f"{' · BE lock arms at +2R' if tag == BE_STRATEGY else ''}\n"
                f"Context: {fmt_context(ctx)}")
        if _alert(strat, text, t, chat_id, dry_run, now):
            maybe_chart_snapshot(
                strat, "ENTRY", side, f"entry ${entry:,.2f}", t,
                chat_id, dry_run, now,
                drawings=entry_drawings(new_trade))
        log_event({"type": "entry", "strategy": tag, "time": fmt_dt(t),
                   "side": side, "entry": round(entry, 2),
                   "stop": round(stop, 2), "target": round(target, 2),
                   "lots": lots, "level": p["level"],
                   "signal_time": p.get("signal_time")})
        log_journal({"type": "entry", "strategy": tag, "time": fmt_dt(t),
                     "side": side, "entry": round(entry, 2),
                     "stop": round(stop, 2), "target": round(target, 2),
                     "lots": lots, "level": p["level"], "ctx": ctx})
        slot["pending"] = None
    elif touched:
        log_event({"type": "retest_outside_prime", "strategy": tag,
                   "time": fmt_dt(t), "side": side, "level": p["level"]})
        _alert(strat,
               f"⌛ NO TRADE — {side} touched outside "
               f"{strat['session_name']} (DEMO)\n"
               f"Touched ${p['level']:,.2f} on the {t:%H:%M} candle "
               f"(candle {candle_no} of {RETEST_WINDOW}), "
               f"outside {strat['window_text']}. No trade.",
               t, chat_id, dry_run, now)
        slot["pending"] = None
    elif expired:
        log_event({"type": "retest_expired", "strategy": tag,
                   "time": fmt_dt(t), "side": side, "level": p["level"]})
        _alert(strat,
               f"⌛ NO TRADE — {side} expired (DEMO)\n"
               f"Price never touched ${p['level']:,.2f} in "
               f"{RETEST_WINDOW} candles "
               f"({parse_dt(p['signal_time']):%H:%M} → "
               f"{parse_dt(p['deadline']):%H:%M}).",
               t, chat_id, dry_run, now)
        slot["pending"] = None
    elif candle_no == RETEST_WINDOW // 2:
        # Still waiting at the mid-window candle: one progress note
        # so the pending setup can be followed on the chart.
        close = float(row["close"])
        dist = abs(close - p["level"])
        if _alert(strat,
                  f"⏳ STILL WAITING — {side} (DEMO)\n"
                  f"Candle {candle_no} of {RETEST_WINDOW} · deadline "
                  f"{parse_dt(p['deadline']):%H:%M}\n"
                  f"Waiting price ${p['level']:,.2f} · price now "
                  f"${close:,.2f} (${dist:,.2f} away).",
                  t, chat_id, dry_run, now):
            maybe_chart_snapshot(
                strat, "PROGRESS", side,
                f"candle {candle_no} of {RETEST_WINDOW} · "
                f"waiting ${p['level']:,.2f}", t, chat_id,
                dry_run, now,
                drawings=progress_drawings(p["level"]))


def _claim_setup(tag, strat, slot, row, k, feats, direction,
                 chat_id, dry_run, now):
    """Claim a breakout bar as this strategy's pending setup."""
    t = row["time"]
    level = float(row["upper"]) if direction == 1 else float(row["lower"])
    atr = float(row["atr"])
    deadline = t + timedelta(minutes=15 * RETEST_WINDOW)
    side = "LONG" if direction == 1 else "SHORT"
    # Perception only: displacement of the breakout bar, stored in
    # pending so the entry can report it (the bar may have scrolled
    # out of the window by then).
    ctx = feats.context(k, direction)
    slot["pending"] = {"dir": direction, "strategy": tag,
                       "level": round(level, 2), "atr": round(atr, 2),
                       "signal_time": fmt_dt(t),
                       "deadline": fmt_dt(deadline),
                       "disp_atr": ctx["disp_atr"]}
    bias, _binfo = usd_bias()
    if bias == 0:
        bias_line = "Dollar filter: no read (fail-open)."
    elif bias == direction:
        bias_line = (f"Dollar filter today: "
                     f"{'longs' if direction == 1 else 'shorts'} allowed.")
    else:
        bias_line = (f"Dollar filter today: "
                     f"{'shorts' if direction == 1 else 'longs'} only — "
                     f"this {side.lower()} will be blocked if it touches.")
    text = (f"👀 BREAKOUT — {side} (DEMO)\n"
            f"Breakout candle: {t:%H:%M} (M15 close "
            f"{'above' if direction == 1 else 'below'} the level)\n"
            f"Waiting price: ${level:,.2f} "
            f"({'highest high' if direction == 1 else 'lowest low'} "
            f"of last 30 candles) — price must come back and touch it\n"
            f"Candle 0 of {RETEST_WINDOW} · deadline candle {deadline:%H:%M}\n"
            f"{bias_line}\n"
            f"Context: {fmt_context(ctx)}")
    if _alert(strat, text, t, chat_id, dry_run, now):
        maybe_chart_snapshot(
            strat, "BREAKOUT", side, f"waiting ${level:,.2f}", t,
            chat_id, dry_run, now,
            drawings=setup_drawings(direction, level, atr))
    log_event({"type": "setup", "strategy": tag, "time": fmt_dt(t),
               "side": side, "level": round(level, 2),
               "atr": round(atr, 2)})
    log_journal({"type": "setup", "strategy": tag, "time": fmt_dt(t),
                 "side": side, "level": round(level, 2),
                 "atr": round(atr, 2), "ctx": ctx})


def advance_state(ind_bars, state, now, chat_id, dry_run,
                  catch_up_guard=True):
    """Run the v13 state machines (Prime + Asia in parallel) over
    closed bars newer than state['last_bar']. Mutates and saves state,
    logs events, sends alerts. Returns (state, processed_count).

    Per bar, in order: exits (all open trades, both strategies),
    pending retest resolution (Prime first), then breakout claim
    (Prime first; a strategy that already has a pending setup
    cannot claim another -- one pending per strategy, one claim
    per breakout -- open trades never block a claim, and block an
    entry only at the open/daily caps: multi-position, 2026-12-18)."""
    normalize_state(state)
    closed = closed_bars(ind_bars, now)  # timestamp-closed only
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
    # Live batch = newest closed bar is fresh. Only then does the
    # catch-up guard apply (backlog bars can't claim/entry). Bulk
    # historical replays pass catch_up_guard=False explicitly.
    live_batch = (catch_up_guard
                  and (now - closed[-1]["time"]) <= timedelta(hours=1))

    # Perception context (FVG/OB/displacement) over the closed bars.
    # Built once per run; queries are point-in-time correct (a zone is
    # only usable once confirmed by bar k, mitigation judged as of k-1).
    feats = BarFeatures(closed)
    start_idx = len(closed) - len(new_bars)
    for j, row in enumerate(new_bars):
        k = start_idx + j
        t = row["time"]
        if row.get("upper") is None or row.get("atr") is None:
            # Cannot evaluate this bar (not enough history in the
            # fetch window), but still advance the marker: freezing
            # last_bar here made every run reprocess the same bars
            # (2026-12-14 Monday bug).
            state["last_bar"] = fmt_dt(t)
            save_state(state)
            continue
        slots = state["strategies"]
        busy_at_start = {tag: bool(slots[tag].get("pending"))
                         for tag in STRATEGY_ORDER}

        # 0. Asia shadow counterfactuals first, so a shadow spawned
        # by this bar's breakeven_lock exit starts next bar.
        _check_shadows(state, row)

        # 1. Active trades: exit checks for every open trade.
        for tag in STRATEGY_ORDER:
            _check_exit(tag, STRATEGIES[tag], slots[tag], row,
                        chat_id, dry_run, now, state=state)

        # 2. Pending retests: Prime resolves before Asia (both may
        # enter on the same bar, subject to the open/daily caps;
        # exits above already freed their open slots).
        for tag in STRATEGY_ORDER:
            _resolve_pending(tag, STRATEGIES[tag], slots[tag], state,
                             row, k, feats, chat_id, dry_run, now,
                             live_batch=live_batch)

        # 3. Fresh breakout close: Prime claims first if its retest
        # window can reach prime (exactly as before, including
        # breakouts formed in Asia/gap hours); Asia claims only what
        # Prime did not, if its window can reach Asia hours. A
        # strategy with a pending setup cannot claim another; open
        # trades do not block a claim (multi-position).
        direction = 0
        if row["close"] > row["upper"]:
            direction = 1
        elif row["close"] < row["lower"]:
            direction = -1
        # Catch-up guard: backlog bars (phone was down / feed gap)
        # still resolve exits and pending retests above, but only a
        # fresh bar may claim a new setup -- no stale alerts/orders.
        if direction and live_batch and (now - t) > timedelta(hours=1):
            direction = 0
        if direction:
            for tag in STRATEGY_ORDER:
                if busy_at_start[tag]:
                    continue
                slot = slots[tag]
                if slot.get("pending"):
                    continue
                if not window_reaches_session(t, STRATEGIES[tag]):
                    continue
                _claim_setup(tag, STRATEGIES[tag], slot, row, k, feats,
                             direction, chat_id, dry_run, now)
                break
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

    if BOT_MEMORY:
        _st = BOT_MEMORY.get("strategy", {})
        print(f"brain v{BOT_MEMORY.get('version', '?')} "
              f"({BOT_MEMORY.get('updated', '?')}): "
              f"{_st.get('name', '?')} retest-{_st.get('retest_window_bars', '?')} — "
              f"{len(BOT_MEMORY.get('lessons', []))} lessons, "
              f"{len(BOT_MEMORY.get('filters_tested', []))} filters tested")

    if args.digest:
        state = load_state()
        if send_alert(demo_digest_text(state), args.chat_id,
                      args.dry_run):
            for caption, drawings in demo_digest_charts(
                    state, now=now):
                maybe_chart_photo(caption, drawings, args.chat_id,
                                  args.dry_run, now)
        return 0

    if not args.force:
        # Coverage: Mon-Fri all day (Asia setups form from 04:00,
        # Asia entries 07:00-16:00, Prime setups from 15:00, Prime
        # entries 18:00-24:00, exits can run past midnight) plus the
        # Sat 00:00-05:15 tail for Friday Prime exits. Weekend
        # daytime is skipped (market closed). Running all weekday
        # hours means Asia entries are processed in real time, never
        # discovered hours late in an evening catch-up.
        minutes = now.hour * 60 + now.minute
        weekday = now.weekday()  # Mon=0 .. Sun=6
        in_window = weekday <= 4 or (weekday == 5 and minutes <= 5 * 60 + 15)
        if not in_window:
            print(f"outside trading window ({now}), skipping")
            return 0

    try:
        bars = fetch_candles()
    except Exception as e:
        # Clean failure (no traceback): missing credentials, network
        # down, feed error -- the daemon logs it and keeps running.
        print(f"watcher: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    save_candles(bars, now=now)  # passive: append new closed bars
    ind = compute_indicators(bars)
    state = load_state()
    advance_state(ind, state, now, args.chat_id, args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
