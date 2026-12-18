#!/usr/bin/env python3
"""Tests for the Homedroid-ported demo watcher.

Run:  python3 -m pytest tests/test_watcher_logic.py -v
  or: python3 tests/test_watcher_logic.py   (stdlib unittest runner)

Covers:
  1. Donchian/ATR values vs the pandas original on historical Exness
     M15 bars (files/exness_15min_6m.json) -- the stdlib port must
     match pandas to 1e-6 where both are defined.
  2. Synthetic setup -> retest -> entry -> target-exit walk, with
     usd_bias mocked to 0 (fail-open).
  3. Demo-account guard: auto_trader refuses a non-demo config
     before touching any credentials.
  4. Sync snapshot: credential/token files are never included.
  5. Watchdog stale decision: fresh / stale / unreachable / outside
     prime.

Live-feed tests are NOT in this file: they need demo credentials and
are done by hand with `main.py --dry-run --once` (see README).
"""
import json
import math
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
GOAL = Path("/home/hatch/workspace/goals/xau-usd-trading-bot")

import exness_watcher as w  # noqa: E402
import watchdog as wd  # noqa: E402
import main as daemon  # noqa: E402
from sync import build_snapshot  # noqa: E402


def load_hist_bars(limit=600):
    # Historical Exness M15 bars from the VM goal workspace. On a
    # machine without that file (e.g. the phone) the pandas-equivalence
    # test skips instead of failing.
    path = Path(os.environ.get(
        "HIST_BARS", str(GOAL / "files" / "exness_15min_6m.json")))
    if not path.exists():
        return None
    with open(path) as f:
        raw = json.load(f)["values"][:limit]
    bars = []
    for b in raw:
        bars.append({
            "time": w.parse_dt(b["time"]),
            "open": float(b["open"]), "high": float(b["high"]),
            "low": float(b["low"]), "close": float(b["close"]),
        })
    bars.sort(key=lambda b: b["time"])
    return bars


class TestIndicatorsVsPandas(unittest.TestCase):
    def test_donchian_atr_matches_pandas(self):
        try:
            import pandas as pd
        except ImportError:
            self.skipTest("pandas not installed in this python")
        bars = load_hist_bars(600)
        if bars is None:
            self.skipTest("historical bars file not available")
        got = w.compute_indicators(bars)
        df = pd.DataFrame([{
            "time": b["time"], "open": b["open"], "high": b["high"],
            "low": b["low"], "close": b["close"]} for b in bars])
        df = df.set_index("time").sort_index()
        df["upper"] = df["high"].shift(1).rolling(30).max()
        df["lower"] = df["low"].shift(1).rolling(30).min()
        hl = df["high"] - df["low"]
        hc = (df["high"] - df["close"].shift(1)).abs()
        lc = (df["low"] - df["close"].shift(1)).abs()
        df["atr"] = pd.concat([hl, hc, lc], axis=1).max(axis=1).rolling(14).mean()
        checked = 0
        for i, row in enumerate(got):
            for key in ("upper", "lower", "atr"):
                exp = df.iloc[i][key]
                if pd.isna(exp):
                    self.assertIsNone(row[key], f"bar {i} {key} should be None")
                else:
                    self.assertAlmostEqual(row[key], float(exp), places=6,
                                           msg=f"bar {i} {key}")
                    checked += 1
        self.assertGreater(checked, 1000, "too few comparable values")


class TestStateMachine(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["DATA_DIR"] = self.tmp.name
        # usd_bias must not hit the network in tests.
        w.usd_bias = lambda: (0, None)
        self._orig_bias = w.usd_bias

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("DATA_DIR", None)

    def _bars(self, closes, start="2026-12-04T18:00:00+07:00"):
        t0 = w.parse_dt(start)
        bars = []
        price = 3600.0
        for i, c in enumerate(closes):
            bars.append({"time": t0 + timedelta(minutes=15 * i),
                         "open": price, "high": max(price, c) + 1.0,
                         "low": min(price, c) - 1.0, "close": c})
            price = c
        return w.compute_indicators(bars)

    def test_setup_retest_entry_target(self):
        # 40 flat bars at 3600 (indicators warm up), then a breakout
        # close above the Donchian upper, then a retest touch, then a
        # run to target. Bars start 12:00 so the breakout lands ~22:00,
        # inside prime hours (a 04:00 breakout is correctly skipped:
        # its 8-bar retest window never reaches prime). ATR is ~2
        # (high-low 2) so stop_dist >= 2.
        closes = [3600.0] * 40
        closes.append(3620.0)   # breakout close
        closes.append(3600.5)   # retest: low 3599.5 <= level ~3601 -> touch
        closes += [3610.0, 3620.0, 3630.0, 3640.0, 3650.0, 3660.0]
        # _bars() starts at 18:00 by default; override the start here.
        t0 = w.parse_dt("2026-12-04T12:00:00+07:00")
        bars, price = [], 3600.0
        for i, c in enumerate(closes):
            bars.append({"time": t0 + timedelta(minutes=15 * i),
                         "open": price, "high": max(price, c) + 1.0,
                         "low": min(price, c) - 1.0, "close": c})
            price = c
        ind = w.compute_indicators(bars)
        state = {"last_bar": None, "pending": None, "active": None}
        now = w.parse_dt("2026-12-04T23:30:00+07:00")
        # First call initialises state at the last closed bar; feed in
        # two passes: init, then process the rest by rewinding last_bar.
        w.advance_state(ind, state, now, "7989720061", True)
        self.assertIsNotNone(state["last_bar"])
        # Rewind to just before the breakout bar and replay.
        state = {"last_bar": w.fmt_dt(ind[39]["time"]),
                 "pending": None, "active": None}
        w.advance_state(ind, state, now, "7989720061", True,
                        catch_up_guard=False)  # bulk replay
        events = []
        logp = Path(self.tmp.name) / "demo_paper_trades.jsonl"
        if logp.exists():
            events = [json.loads(l) for l in logp.read_text().splitlines()]
        types = [e["type"] for e in events]
        self.assertIn("setup", types, f"no setup in {types}")
        self.assertIn("entry", types, f"no entry in {types}")
        entry = next(e for e in events if e["type"] == "entry")
        self.assertEqual(entry["side"], "LONG")
        self.assertGreater(entry["stop"], 0)
        self.assertGreater(entry["target"], entry["entry"])
        self.assertLess(entry["stop"], entry["entry"])
        # Target is 2.5x stop distance above entry; the run to 3660
        # should close it at target (or timeout/stop -- either way an
        # exit event must exist by the end of the replay).
        self.assertIn("exit", types, f"no exit in {types}")

    def test_stop_too_small_is_logged_not_entered(self):
        # ATR < $2: bars with a $1 range.
        closes = [3600.0] * 40 + [3600.5, 3599.0]
        bars = []
        t0 = w.parse_dt("2026-12-04T18:00:00+07:00")
        price = 3600.0
        for i, c in enumerate(closes):
            bars.append({"time": t0 + timedelta(minutes=15 * i),
                         "open": price, "high": max(price, c) + 0.5,
                         "low": min(price, c) - 0.5, "close": c})
            price = c
        ind = w.compute_indicators(bars)
        state = {"last_bar": w.fmt_dt(ind[39]["time"]),
                 "pending": None, "active": None}
        now = w.parse_dt("2026-12-04T23:00:00+07:00")
        w.advance_state(ind, state, now, "7989720061", True)
        self.assertIsNone(state.get("active"))

    def test_blocked_setup_alerts_no_trade(self):
        # Dollar filter blocks a LONG touch: the resolution must be
        # announced (not silent), with the candle position.
        import io
        from contextlib import redirect_stdout
        w.usd_bias = lambda: (-1, None)  # shorts only
        closes = [3600.0] * 40 + [3620.0, 3600.5, 3610.0]
        t0 = w.parse_dt("2026-12-04T12:00:00+07:00")
        bars, price = [], 3600.0
        for i, c in enumerate(closes):
            bars.append({"time": t0 + timedelta(minutes=15 * i),
                         "open": price, "high": max(price, c) + 1.0,
                         "low": min(price, c) - 1.0, "close": c})
            price = c
        ind = w.compute_indicators(bars)
        state = {"last_bar": w.fmt_dt(ind[39]["time"]),
                 "pending": None, "active": None}
        # Touch bar 22:15 closes 22:30; loop wakes +45s. The 22:30
        # bar is still forming and must not be processed yet.
        now = w.parse_dt("2026-12-04T22:30:45+07:00")
        buf = io.StringIO()
        with redirect_stdout(buf):
            w.advance_state(ind, state, now, "7989720061", True)
        out = buf.getvalue()
        self.assertIn("BREAKOUT", out)
        self.assertIn("Waiting price", out)
        self.assertIn("NO TRADE", out)
        self.assertIn("blocked", out)
        self.assertIn("candle 1 of 12", out)
        self.assertNotIn("ENTRY", out)
        self.assertIsNone(state.get("active"))
        self.assertIsNone(state.get("pending"))

    def test_expired_setup_alerts_and_progress_note(self):
        # Price never comes back: one mid-window progress note, then
        # an expiry announcement. Neither may be silent.
        import io
        from contextlib import redirect_stdout
        closes = [3600.0] * 40 + [3620.0] + [3630.0] * 14
        t0 = w.parse_dt("2026-12-04T12:00:00+07:00")
        bars, price = [], 3600.0
        for i, c in enumerate(closes):
            bars.append({"time": t0 + timedelta(minutes=15 * i),
                         "open": price, "high": max(price, c) + 1.0,
                         "low": min(price, c) - 1.0, "close": c})
            price = c
        ind = w.compute_indicators(bars)
        state = {"last_bar": w.fmt_dt(ind[39]["time"]),
                 "pending": None, "active": None}
        now = w.parse_dt("2026-12-05T02:00:00+07:00")
        buf = io.StringIO()
        with redirect_stdout(buf):
            w.advance_state(ind, state, now, "7989720061", True,
                            catch_up_guard=False)  # bulk replay
        out = buf.getvalue()
        self.assertIn("STILL WAITING", out)
        self.assertIn("Candle 6 of 12", out)
        self.assertIn("expired", out)
        self.assertNotIn("ENTRY", out)
        self.assertIsNone(state.get("pending"))


class TestDemoGuard(unittest.TestCase):
    def test_non_demo_config_refused_before_credentials(self):
        import auto_trader as at
        with tempfile.TemporaryDirectory() as td:
            os.environ["DATA_DIR"] = td
            cfg = Path(td) / "bad_config.json"
            cfg.write_text(json.dumps({
                "account_id": "99999999999", "chat_id": 7989720061,
                "currency": "USC", "mode": "live", "risk_usd": 100,
                "symbol": "XAUUSD", "warn_balance_multiple": 10}))
            rc = at.main(["--config", str(cfg), "--dry-run", "--print-only"])
            self.assertEqual(rc, 1)
            os.environ.pop("DATA_DIR", None)


class TestSyncExcludesSecrets(unittest.TestCase):
    def test_snapshot_never_includes_credentials(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / "demo_state.json").write_text(json.dumps(
                {"last_bar": None, "pending": None, "active": None}))
            (p / ".credentials_demo").write_text(json.dumps({
                "api_key": "SECRET-API-KEY", "private_key": "a" * 128,
                "account_id": "30000281018", "gateway": "https://x"}))
            (p / ".env").write_text("TELEGRAM_BOT_TOKEN=SECRET-TOKEN\n")
            snap = build_snapshot(p)
            blob = json.dumps(snap)
            self.assertNotIn("SECRET-API-KEY", blob)
            self.assertNotIn("SECRET-TOKEN", blob)
            self.assertNotIn("credentials", blob.lower())
            self.assertIn("demo_state.json", snap["files"])


class TestWatchdogStale(unittest.TestCase):
    def _prime(self):
        return datetime(2026, 12, 4, 19, 0, tzinfo=w.PP)  # Fri 19:00

    def test_fresh_is_ok(self):
        now = self._prime()
        h = {"last_successful_run": (now - timedelta(minutes=10)).isoformat(),
             "last_run": (now - timedelta(minutes=10)).isoformat()}
        stale, _ = wd.is_stale(h, now)
        self.assertFalse(stale)

    def test_stale_after_30_min_in_prime(self):
        now = self._prime()
        h = {"last_successful_run": (now - timedelta(minutes=45)).isoformat()}
        stale, reason = wd.is_stale(h, now)
        self.assertTrue(stale)
        self.assertIn("45 min", reason)

    def test_unreachable_needs_two_failures(self):
        now = self._prime()
        stale, _ = wd.is_stale(None, now, consecutive_failures=1)
        self.assertFalse(stale)
        stale, _ = wd.is_stale(None, now, consecutive_failures=2)
        self.assertTrue(stale)

    def test_outside_prime_is_not_stale(self):
        now = datetime(2026, 12, 5, 10, 0, tzinfo=w.PP)  # Sat 10:00
        h = {"last_successful_run": (now - timedelta(hours=5)).isoformat()}
        stale, _ = wd.is_stale(h, now)
        self.assertFalse(stale)


class TestIntelligentBot(unittest.TestCase):
    """Intelligent-bot additions: OpenMobius perception (FVG/OB/
    displacement), trade journal, brain file, sync of the journal."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["DATA_DIR"] = self.tmp.name
        # usd_bias must not hit the network in tests.
        w.usd_bias = lambda: (0, None)

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("DATA_DIR", None)

    def test_extractor_finds_fvgs_and_obs_on_real_bars(self):
        bars = load_hist_bars(600)
        if bars is None:
            self.skipTest("historical bars file not available")
        ind = w.compute_indicators(bars)
        feats = w.BarFeatures(ind[:-1])
        self.assertGreater(len(feats.fvgs), 0, "no FVGs on real bars")
        self.assertGreater(len(feats.obs), 0, "no OBs on real bars")
        k = len(ind) // 2
        ctx = feats.context(k, 1)
        self.assertIsInstance(ctx["fvg"], bool)
        self.assertIsInstance(ctx["ob"], bool)
        self.assertIn("disp_atr", ctx)
        s = w.fmt_context(ctx)
        self.assertIn("FVG:", s)
        self.assertIn("OB:", s)
        self.assertIn("disp:", s)

    def test_setup_entry_journal_and_alert_context(self):
        # Synthetic setup -> retest -> entry (same shape as the
        # existing walk); check the journal lines + alert context.
        import io
        from contextlib import redirect_stdout
        closes = [3600.0] * 40
        closes.append(3620.0)   # breakout close
        closes.append(3600.5)   # retest touch
        closes += [3610.0, 3620.0, 3630.0]
        t0 = w.parse_dt("2026-12-04T12:00:00+07:00")
        bars, price = [], 3600.0
        for i, c in enumerate(closes):
            bars.append({"time": t0 + timedelta(minutes=15 * i),
                         "open": price, "high": max(price, c) + 1.0,
                         "low": min(price, c) - 1.0, "close": c})
            price = c
        ind = w.compute_indicators(bars)
        state = {"last_bar": w.fmt_dt(ind[39]["time"]),
                 "pending": None, "active": None}
        now = w.parse_dt("2026-12-04T23:30:00+07:00")
        buf = io.StringIO()
        with redirect_stdout(buf):
            w.advance_state(ind, state, now, "7989720061", True,
                            catch_up_guard=False)  # bulk replay
        out = buf.getvalue()
        self.assertIn("FVG:", out, "no context string in alerts")
        self.assertIn("disp:", out)
        jpath = Path(self.tmp.name) / "trade_journal.jsonl"
        self.assertTrue(jpath.exists(), "no trade journal written")
        lines = [json.loads(l) for l in jpath.read_text().splitlines()
                 if l.strip()]
        types = [e["type"] for e in lines]
        self.assertIn("setup", types)
        self.assertIn("entry", types)
        entry = next(e for e in lines if e["type"] == "entry")
        ctx = entry["ctx"]
        self.assertIn("fvg", ctx)
        self.assertIn("ob", ctx)
        self.assertIn("disp_atr", ctx)
        for e in lines:
            self.assertIn("ts", e, "journal line missing timestamp")
            self.assertIn("time", e)

    def test_brain_file_loads_and_fails_open(self):
        m = w.load_bot_memory()
        self.assertIsInstance(m, dict)
        self.assertEqual(m.get("version"), "1.1.13")
        self.assertEqual(m.get("strategy", {}).get("retest_window_bars"), 12)
        # Missing file -> {} (fail-open, no exception).
        self.assertEqual(w.load_bot_memory("/nonexistent/bot_memory.json"), {})
        # Temporarily rename the real file away -> {}.
        real = Path(w.HERE) / "bot_memory.json"
        tmp = real.with_suffix(".json.test-tmp")
        try:
            real.rename(tmp)
            self.assertEqual(w.load_bot_memory(), {})
        finally:
            if tmp.exists():
                tmp.rename(real)

    def test_no_pandas_or_numpy_imports_in_watcher(self):
        src = Path(w.__file__).read_text()
        for bad in ("import pandas", "import numpy",
                    "from pandas", "from numpy"):
            self.assertNotIn(bad, src, f"watcher imports {bad}")

    def test_sync_includes_journal(self):
        from sync import build_snapshot
        p = Path(self.tmp.name)
        (p / "demo_state.json").write_text(json.dumps(
            {"last_bar": None, "pending": None, "active": None}))
        (p / "trade_journal.jsonl").write_text(
            json.dumps({"type": "setup",
                        "time": "2026-12-10 20:00:00+07:00",
                        "side": "LONG", "level": 3790.0, "atr": 9.2,
                        "ctx": {"fvg": True, "ob": False,
                                "disp_atr": 1.2}}) + "\n")
        snap = build_snapshot(p)
        self.assertIn("trade_journal.jsonl", snap["files"])
        self.assertNotIn("SECRET", json.dumps(snap))


class TestAliveNotes(unittest.TestCase):
    """Alive-note heartbeat: prime-start note once per evening, and
    one end-of-session recap after EVERY session per strategy
    (quiet sessions keep the bars-processed alive proof). State
    lives in DATA_DIR/alive_notes.json."""

    # Monday 2026-12-07 is the prime evening; Tuesday 2026-12-08
    # 00:30 is the first loop run after it ends.
    MON = datetime(2026, 12, 7, 18, 0, tzinfo=w.PP)
    TUE_0030 = datetime(2026, 12, 8, 0, 30, tzinfo=w.PP)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["DATA_DIR"] = self.tmp.name
        self.sent = []

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("DATA_DIR", None)

    def rec(self, text, chat_id=None, dry_run=False):
        self.sent.append(text)
        return True

    def write_state(self, last_bar):
        p = Path(self.tmp.name) / "demo_state.json"
        p.write_text(json.dumps({"last_bar": last_bar, "pending": None,
                                 "active": None}))

    def write_log(self, events):
        p = Path(self.tmp.name) / "demo_paper_trades.jsonl"
        p.write_text("".join(json.dumps(e) + "\n" for e in events))

    def write_notes(self, notes):
        p = Path(self.tmp.name) / "alive_notes.json"
        p.write_text(json.dumps(notes))

    def write_state_full(self, last_bar, prime_active=None,
                         asia_active=None):
        p = Path(self.tmp.name) / "demo_state.json"
        p.write_text(json.dumps({
            "last_bar": last_bar,
            "strategies": {
                "prime": {"pending": None, "active": prime_active},
                "asia": {"pending": None, "active": asia_active}}}))

    def prime_start(self, when=None):
        return daemon.maybe_alive_notes(
            when or self.MON, dry_run=False, send_fn=self.rec)

    def test_evening_date_for_prime_window(self):
        f = daemon.evening_date_for
        self.assertEqual(f(datetime(2026, 12, 7, 18, 0, tzinfo=w.PP)),
                         datetime(2026, 12, 7).date())
        self.assertEqual(f(datetime(2026, 12, 7, 23, 59, tzinfo=w.PP)),
                         datetime(2026, 12, 7).date())
        # Tue 00:00-00:15 tail belongs to Monday's evening.
        self.assertEqual(f(datetime(2026, 12, 8, 0, 0, tzinfo=w.PP)),
                         datetime(2026, 12, 7).date())
        self.assertEqual(f(datetime(2026, 12, 8, 0, 15, tzinfo=w.PP)),
                         datetime(2026, 12, 7).date())
        self.assertIsNone(f(datetime(2026, 12, 8, 0, 16, tzinfo=w.PP)))
        self.assertIsNone(f(datetime(2026, 12, 7, 17, 59, tzinfo=w.PP)))
        # Monday 00:00 is not a tail (Sunday has no prime).
        self.assertIsNone(f(datetime(2026, 12, 7, 0, 30, tzinfo=w.PP)))
        # Sunday has no prime.
        self.assertIsNone(f(datetime(2026, 12, 13, 18, 0, tzinfo=w.PP)))
        # Saturday 00:00 tail belongs to Friday's evening.
        self.assertEqual(f(datetime(2026, 12, 12, 0, 0, tzinfo=w.PP)),
                         datetime(2026, 12, 11).date())

    def test_prime_start_fires_once_and_survives_restart(self):
        text = self.prime_start()
        self.assertIsNotNone(text)
        self.assertIn("Watching tonight", text)
        self.assertIn("v13", text)
        self.assertIn("retest-12", text)
        self.assertIn("brain v1.1.13", text)
        self.assertIn("prime 18:00", text)
        self.assertEqual(len(self.sent), 1)
        notes = json.loads((Path(self.tmp.name)
                            / "alive_notes.json").read_text())
        self.assertEqual(notes["prime"]["date"], "2026-12-07")
        self.assertTrue(notes["prime"]["start_sent"])
        # Later prime runs, the tail, and a "restart" (same DATA_DIR,
        # state re-read from disk) must not resend.
        self.assertIsNone(self.prime_start(
            datetime(2026, 12, 7, 18, 15, tzinfo=w.PP)))
        self.assertIsNone(self.prime_start(
            datetime(2026, 12, 8, 0, 0, tzinfo=w.PP)))
        self.assertIsNone(self.prime_start(
            datetime(2026, 12, 7, 18, 30, tzinfo=w.PP)))
        self.assertEqual(len(self.sent), 1)

    def test_quiet_recap_on_quiet_night(self):
        self.prime_start()
        self.write_state("2026-12-08 00:15:00+07:00")
        self.write_log([])  # no events at all
        text = daemon.maybe_alive_notes(self.TUE_0030, dry_run=False,
                                        send_fn=self.rec)
        self.assertIsNotNone(text)
        self.assertIn("🟢 PRIME · Session recap — Mon Dec 7", text)
        self.assertIn("No setups tonight", text)
        self.assertIn("ran fine", text)
        self.assertIn("processed 26 bars", text)
        self.assertEqual(len(self.sent), 2)
        # Second run after prime must not resend (once per session,
        # across restarts: state is re-read from disk each call).
        self.assertIsNone(daemon.maybe_alive_notes(
            datetime(2026, 12, 8, 0, 45, tzinfo=w.PP), dry_run=False,
            send_fn=self.rec))
        self.assertEqual(len(self.sent), 2)

    def test_recap_when_night_had_setup(self):
        # Recaps send after EVERY session now, not only quiet ones.
        self.prime_start()
        self.write_state("2026-12-08 00:15:00+07:00")
        self.write_log([{"type": "setup", "time": "2026-12-07 20:00:00+07:00",
                         "side": "LONG", "level": 3790.0, "atr": 9.2}])
        text = daemon.maybe_alive_notes(self.TUE_0030, dry_run=False,
                                        send_fn=self.rec)
        self.assertIsNotNone(text)
        self.assertIn("Session recap — Mon Dec 7", text)
        self.assertIn("Setups: 1 · Trades: 0 · Blocked: 0 · Expired: 0",
                      text)
        self.assertIn("Still waiting at session end: 1", text)
        self.assertIn("Net: 0.00R ($0) — no trade taken", text)
        self.assertEqual(len(self.sent), 2)
        # Once only: later runs in the window must not resend.
        self.assertIsNone(daemon.maybe_alive_notes(
            datetime(2026, 12, 8, 0, 45, tzinfo=w.PP), dry_run=False,
            send_fn=self.rec))
        self.assertEqual(len(self.sent), 2)

    def test_quiet_recap_when_bot_died_mid_evening(self):
        self.prime_start()
        # Last bar 19:45 -- the bot stopped mid-evening, so the recap
        # must not claim "ran fine" even though no events were logged.
        self.write_state("2026-12-07 19:45:00+07:00")
        self.write_log([])
        text = daemon.maybe_alive_notes(self.TUE_0030, dry_run=False,
                                        send_fn=self.rec)
        self.assertIsNotNone(text)
        self.assertIn("No setups tonight", text)
        self.assertNotIn("ran fine", text)
        self.assertIn("did not run through session end", text)

    def test_corrupt_state_file_fails_open(self):
        (Path(self.tmp.name) / "alive_notes.json").write_text("{not json")
        text = self.prime_start()
        self.assertIsNotNone(text)
        self.assertIn("Watching tonight", text)
        notes = json.loads((Path(self.tmp.name)
                            / "alive_notes.json").read_text())
        self.assertTrue(notes["prime"]["start_sent"])

    def test_dry_run_does_not_persist(self):
        text = daemon.maybe_alive_notes(self.MON, dry_run=True,
                                        send_fn=self.rec)
        self.assertIsNotNone(text)
        self.assertFalse((Path(self.tmp.name)
                          / "alive_notes.json").exists(),
                         "dry-run must not consume the note")
        # A real run afterwards still sends and persists.
        text2 = self.prime_start()
        self.assertIsNotNone(text2)
        self.assertTrue((Path(self.tmp.name)
                         / "alive_notes.json").exists())

    def test_send_failure_retries_next_run(self):
        def fail(text, chat_id=None, dry_run=False):
            return False
        self.assertIsNone(daemon.maybe_alive_notes(
            self.MON, dry_run=False, send_fn=fail))
        self.assertFalse((Path(self.tmp.name)
                          / "alive_notes.json").exists())
        # Next run with a working sender sends and persists.
        self.assertIsNotNone(self.prime_start(
            datetime(2026, 12, 7, 18, 15, tzinfo=w.PP)))
        self.assertEqual(len(self.sent), 1)

    def test_no_note_outside_prime_or_sunday(self):
        # Monday midday is inside the Asia session now: the Asia
        # start note fires (tagged), exactly once.
        text = daemon.maybe_alive_notes(
            datetime(2026, 12, 7, 12, 0, tzinfo=w.PP), dry_run=False,
            send_fn=self.rec)
        self.assertIsNotNone(text)
        self.assertIn("🟡 ASIA", text)
        self.assertIn("Watching Asia session", text)
        self.assertIsNone(daemon.maybe_alive_notes(
            datetime(2026, 12, 7, 12, 15, tzinfo=w.PP), dry_run=False,
            send_fn=self.rec))
        self.sent.clear()
        self.assertIsNone(daemon.maybe_alive_notes(
            datetime(2026, 12, 13, 18, 0, tzinfo=w.PP), dry_run=False,
            send_fn=self.rec))
        # Monday 00:30 after a Sunday (no prime evening) -> no note.
        self.assertIsNone(daemon.maybe_alive_notes(
            datetime(2026, 12, 14, 0, 30, tzinfo=w.PP), dry_run=False,
            send_fn=self.rec))
        self.assertEqual(len(self.sent), 0)

    def test_bars_processed_and_event_count(self):
        ev = datetime(2026, 12, 7).date()
        self.write_state("2026-12-08 00:15:00+07:00")
        self.assertEqual(daemon.bars_processed(ev), 26)
        self.write_state("2026-12-07 23:45:00+07:00")
        self.assertEqual(daemon.bars_processed(ev), 24)
        self.write_state(None)
        self.assertIsNone(daemon.bars_processed(ev))
        self.write_log([
            {"type": "setup", "time": "2026-12-07 20:00:00+07:00",
             "side": "LONG", "level": 3790.0, "atr": 9.2},
            {"type": "blocked", "time": "2026-12-07 21:00:00+07:00",
             "side": "SHORT", "reason": "usd_bias", "entry": 3795.0,
             "level": 3790.0},
            # Asia-tagged evening event: must not count for Prime.
            {"type": "exit", "strategy": "asia",
             "time": "2026-12-07 19:00:00+07:00",
             "entry_time": "2026-12-07 15:00:00+07:00",
             "side": "LONG", "outcome": "target",
             "net_R": 1.0, "pnl_usd": 100},
            # Outside the evening window: must not count.
            {"type": "setup", "time": "2026-12-07 14:00:00+07:00",
             "side": "LONG", "level": 3790.0, "atr": 9.2},
            # Not a setup/entry/exit/block: must not count.
            {"type": "retest_expired", "time": "2026-12-07 22:00:00+07:00",
             "side": "LONG", "level": 3790.0},
        ])
        self.assertEqual(daemon.count_evening_events(ev), 2)

    def test_prime_recap_tonight_shape_migration_due(self):
        # Fri Dec 11 session, pre-recap state shape: start note sent,
        # no end-of-session note yet. New code first running inside
        # Sat 00:15-02:00 must send tonight's recap.
        self.write_notes({"prime": {"date": "2026-12-11",
                                     "start_sent": True,
                                     "quiet_sent": False},
                          "asia": {}})
        self.write_state("2026-12-12 00:15:00+07:00")
        self.write_log([
            {"type": "setup", "time": "2026-12-11 15:00:00+07:00",
             "side": "LONG", "level": 3702.76, "atr": 10.56},
            {"type": "retest_expired",
             "time": "2026-12-11 18:15:00+07:00",
             "side": "LONG", "level": 3702.76},
            {"type": "setup", "time": "2026-12-11 18:30:00+07:00",
             "side": "LONG", "level": 3735.21, "atr": 8.36},
            {"type": "blocked", "time": "2026-12-11 18:45:00+07:00",
             "side": "LONG", "reason": "usd_bias", "entry": 3737.17,
             "level": 3735.21},
            # Asia-tagged setup in the 15:00-16:00 overlap: the tag
            # keeps it out of the Prime recap (no double counting).
            {"type": "setup", "strategy": "asia",
             "time": "2026-12-11 15:30:00+07:00",
             "side": "SHORT", "level": 3690.0, "atr": 8.0},
        ])
        sat_0030 = datetime(2026, 12, 12, 0, 30, tzinfo=w.PP)
        text = daemon.maybe_alive_notes(sat_0030, dry_run=False,
                                        send_fn=self.rec)
        self.assertEqual(
            text,
            "🟢 PRIME · Session recap — Fri Dec 11\n"
            "Setups: 2 · Trades: 0 · Blocked: 1 (dollar filter) · "
            "Expired: 1\n"
            "Net: 0.00R ($0) — no trade taken")
        notes = json.loads((Path(self.tmp.name)
                            / "alive_notes.json").read_text())
        self.assertEqual(notes["prime"]["recap_date"], "2026-12-11")
        # Once per session, across restarts.
        self.assertIsNone(daemon.maybe_alive_notes(
            datetime(2026, 12, 12, 0, 45, tzinfo=w.PP),
            dry_run=False, send_fn=self.rec))
        self.assertEqual(len(self.sent), 1)

    def test_migration_quiet_note_already_sent_not_resent(self):
        # Old code already sent the quiet note (quiet_sent + quiet
        # session + ran through): migration must not resend a recap.
        self.write_notes({"prime": {"date": "2026-12-07",
                                     "start_sent": True,
                                     "quiet_sent": True},
                          "asia": {}})
        self.write_state("2026-12-08 00:15:00+07:00")
        self.write_log([])
        self.assertIsNone(daemon.maybe_alive_notes(
            self.TUE_0030, dry_run=False, send_fn=self.rec))
        self.assertEqual(len(self.sent), 0)
        notes = json.loads((Path(self.tmp.name)
                            / "alive_notes.json").read_text())
        self.assertEqual(notes["prime"]["recap_date"], "2026-12-07")

    def test_migration_resolved_nonquiet_still_recaps(self):
        # Old code set quiet_sent to resolve a NON-quiet session
        # without sending anything: the recap is still due.
        self.write_notes({"prime": {"date": "2026-12-07",
                                     "start_sent": True,
                                     "quiet_sent": True},
                          "asia": {}})
        self.write_state("2026-12-08 00:15:00+07:00")
        self.write_log([{"type": "setup",
                         "time": "2026-12-07 20:00:00+07:00",
                         "side": "LONG", "level": 3790.0, "atr": 9.2}])
        text = daemon.maybe_alive_notes(self.TUE_0030, dry_run=False,
                                        send_fn=self.rec)
        self.assertIsNotNone(text)
        self.assertIn("Session recap — Mon Dec 7", text)
        self.assertEqual(len(self.sent), 1)

    def test_prime_recap_closed_trade_net(self):
        self.prime_start()
        self.write_state("2026-12-08 00:15:00+07:00")
        self.write_log([
            {"type": "setup", "time": "2026-12-07 20:15:00+07:00",
             "side": "LONG", "level": 3791.13, "atr": 11.19},
            {"type": "entry", "time": "2026-12-07 20:30:00+07:00",
             "side": "LONG", "entry": 3784.11, "stop": 3772.91,
             "target": 3812.08, "lots": 0.08, "level": 3791.13},
            {"type": "exit", "time": "2026-12-07 20:45:00+07:00",
             "side": "LONG", "outcome": "stop", "exit_price": 3772.91,
             "net_R": -1.03, "pnl_usd": -103, "entry": 3784.11,
             "entry_time": "2026-12-07 20:30:00+07:00"},
        ])
        text = daemon.maybe_alive_notes(self.TUE_0030, dry_run=False,
                                        send_fn=self.rec)
        self.assertIn("Setups: 1 · Trades: 1 · Blocked: 0 · Expired: 0",
                      text)
        self.assertIn("• LONG 20:30 @ $3,784.11 → exit 20:45, "
                      "stop hit, -1.03R (-103$)", text)
        self.assertIn("Net: -1.03R (-103$)", text)

    def test_prime_recap_open_trade_excluded_from_net(self):
        self.prime_start()
        self.write_state_full(
            "2026-12-08 00:15:00+07:00",
            prime_active={"dir": 1, "strategy": "prime",
                          "entry": 3800.0, "stop": 3790.0,
                          "target": 3825.0, "stop_dist": 10.0,
                          "entry_time": "2026-12-07 23:30:00+07:00",
                          "bars_held": 2, "ctx": None})
        self.write_log([
            {"type": "setup", "time": "2026-12-07 22:15:00+07:00",
             "side": "LONG", "level": 3795.0, "atr": 10.0},
            {"type": "entry", "time": "2026-12-07 23:30:00+07:00",
             "side": "LONG", "entry": 3800.0, "stop": 3790.0,
             "target": 3825.0, "lots": 0.1, "level": 3795.0},
        ])
        text = daemon.maybe_alive_notes(self.TUE_0030, dry_run=False,
                                        send_fn=self.rec)
        self.assertIn("Trades: 1", text)
        self.assertIn("• Still open: LONG 23:30 @ $3,800.00 · "
                      "stop $3,790.00 · target $3,825.00 (not in net)",
                      text)
        self.assertIn("Net: 0.00R ($0) — trade still open", text)

    def test_prime_recap_exit_after_window_not_in_net(self):
        # Exit at 00:00 is outside [15:00, 24:00): it belongs to no
        # recap (exit alert only), so net stays 0.
        self.prime_start()
        self.write_state("2026-12-08 00:15:00+07:00")
        self.write_log([
            {"type": "setup", "time": "2026-12-07 23:00:00+07:00",
             "side": "LONG", "level": 3795.0, "atr": 10.0},
            {"type": "entry", "time": "2026-12-07 23:45:00+07:00",
             "side": "LONG", "entry": 3800.0, "stop": 3790.0,
             "target": 3825.0, "lots": 0.1, "level": 3795.0},
            {"type": "exit", "time": "2026-12-08 00:00:00+07:00",
             "side": "LONG", "outcome": "target",
             "exit_price": 3825.0, "net_R": 2.47, "pnl_usd": 247,
             "entry": 3800.0,
             "entry_time": "2026-12-07 23:45:00+07:00"},
        ])
        text = daemon.maybe_alive_notes(self.TUE_0030, dry_run=False,
                                        send_fn=self.rec)
        self.assertIn("result after session end", text)
        self.assertIn("Net: 0.00R ($0) — result after session end",
                      text)
        self.assertNotIn("+2.47R", text)

    def test_asia_recap_active(self):
        self.write_state("2026-12-14 15:45:00+07:00")
        self.write_log([
            {"type": "setup", "strategy": "asia",
             "time": "2026-12-14 08:00:00+07:00",
             "side": "LONG", "level": 3700.0, "atr": 9.0},
            {"type": "blocked", "strategy": "asia",
             "time": "2026-12-14 08:15:00+07:00", "side": "LONG",
             "reason": "slot_occupied", "blocker": "prime",
             "entry": 3701.0, "level": 3700.0},
            {"type": "setup", "strategy": "asia",
             "time": "2026-12-14 09:00:00+07:00",
             "side": "SHORT", "level": 3680.0, "atr": 9.0},
            {"type": "retest_expired", "strategy": "asia",
             "time": "2026-12-14 12:00:00+07:00",
             "side": "SHORT", "level": 3680.0},
            {"type": "setup", "strategy": "asia",
             "time": "2026-12-14 10:30:00+07:00",
             "side": "LONG", "level": 3710.0, "atr": 10.0},
            {"type": "entry", "strategy": "asia",
             "time": "2026-12-14 11:00:00+07:00", "side": "LONG",
             "entry": 3712.0, "stop": 3702.0, "target": 3737.0,
             "lots": 0.1, "level": 3710.0},
            {"type": "exit", "strategy": "asia",
             "time": "2026-12-14 12:30:00+07:00", "side": "LONG",
             "outcome": "target", "exit_price": 3737.0,
             "net_R": 2.47, "pnl_usd": 247, "entry": 3712.0,
             "entry_time": "2026-12-14 11:00:00+07:00"},
            {"type": "setup", "strategy": "asia",
             "time": "2026-12-14 13:00:00+07:00",
             "side": "LONG", "level": 3740.0, "atr": 1.5},
            {"type": "stop_too_small", "strategy": "asia",
             "time": "2026-12-14 13:15:00+07:00", "side": "LONG",
             "level": 3740.0, "atr": 1.5},
            # Untagged = Prime: must not leak into the Asia recap.
            {"type": "setup", "time": "2026-12-14 15:00:00+07:00",
             "side": "LONG", "level": 3750.0, "atr": 9.0},
        ])
        text = daemon.maybe_alive_notes(
            datetime(2026, 12, 14, 16, 30, tzinfo=w.PP),
            dry_run=False, send_fn=self.rec)
        self.assertIsNotNone(text)
        self.assertIn("🟡 ASIA · Session recap — Mon Dec 14", text)
        self.assertIn("Setups: 4 · Trades: 1 · "
                      "Blocked: 1 (slot occupied) · Expired: 1 · "
                      "Skipped (stop too small): 1", text)
        self.assertIn("• LONG 11:00 @ $3,712.00 → exit 12:30, "
                      "target hit, +2.47R (+247$)", text)
        self.assertIn("Net: +2.47R (+247$)", text)
        # Once only.
        self.assertIsNone(daemon.maybe_alive_notes(
            datetime(2026, 12, 14, 16, 45, tzinfo=w.PP),
            dry_run=False, send_fn=self.rec))
        self.assertEqual(len(self.sent), 1)

    def test_asia_recap_quiet(self):
        self.write_state("2026-12-14 15:45:00+07:00")
        self.write_log([])
        text = daemon.maybe_alive_notes(
            datetime(2026, 12, 14, 16, 30, tzinfo=w.PP),
            dry_run=False, send_fn=self.rec)
        self.assertIsNotNone(text)
        self.assertIn("🟡 ASIA · Session recap — Mon Dec 14", text)
        self.assertIn("No Asia setups today", text)
        self.assertIn("ran fine", text)
        self.assertIn("processed 36 bars", text)
        self.assertIsNone(daemon.maybe_alive_notes(
            datetime(2026, 12, 14, 17, 0, tzinfo=w.PP),
            dry_run=False, send_fn=self.rec))
        self.assertEqual(len(self.sent), 1)

    def test_no_recap_outside_window_or_weekend(self):
        self.write_state("2026-12-14 15:45:00+07:00")
        self.write_log([])
        for when in (datetime(2026, 12, 12, 16, 30, tzinfo=w.PP),
                     # Saturday: no Asia session.
                     datetime(2026, 12, 13, 0, 30, tzinfo=w.PP),
                     # Sunday early: Sat evening has no prime.
                     datetime(2026, 12, 14, 0, 30, tzinfo=w.PP),
                     # Monday early: Sun evening has no prime.
                     datetime(2026, 12, 8, 2, 0, tzinfo=w.PP),
                     # Prime recap window closed: stale, skipped.
                     datetime(2026, 12, 8, 2, 30, tzinfo=w.PP)):
            self.assertIsNone(daemon.maybe_alive_notes(
                when, dry_run=False, send_fn=self.rec), when)
        self.assertEqual(len(self.sent), 0)

    def test_recap_send_failure_retries_and_dry_run(self):
        self.write_state("2026-12-08 00:15:00+07:00")
        self.write_log([{"type": "setup",
                         "time": "2026-12-07 20:00:00+07:00",
                         "side": "LONG", "level": 3790.0, "atr": 9.2}])
        def fail(text, chat_id=None, dry_run=False):
            return False
        self.assertIsNone(daemon.maybe_alive_notes(
            self.TUE_0030, dry_run=False, send_fn=fail))
        self.assertFalse((Path(self.tmp.name)
                          / "alive_notes.json").exists())
        # Dry-run shows the recap without consuming it.
        text = daemon.maybe_alive_notes(self.TUE_0030, dry_run=True,
                                        send_fn=self.rec)
        self.assertIn("Session recap — Mon Dec 7", text)
        self.assertFalse((Path(self.tmp.name)
                          / "alive_notes.json").exists())
        # A real run afterwards still sends and persists.
        text = daemon.maybe_alive_notes(
            datetime(2026, 12, 8, 0, 45, tzinfo=w.PP),
            dry_run=False, send_fn=self.rec)
        self.assertIn("Session recap — Mon Dec 7", text)
        notes = json.loads((Path(self.tmp.name)
                            / "alive_notes.json").read_text())
        self.assertEqual(notes["prime"]["recap_date"], "2026-12-07")

    def test_recap_date_survives_next_start_note(self):
        self.prime_start()
        self.write_state("2026-12-08 00:15:00+07:00")
        self.write_log([])
        daemon.maybe_alive_notes(self.TUE_0030, dry_run=False,
                                 send_fn=self.rec)
        # Tuesday evening start note resets the slot but must keep
        # the recap guard for Monday's session.
        text = daemon.maybe_alive_notes(
            datetime(2026, 12, 8, 18, 0, tzinfo=w.PP),
            dry_run=False, send_fn=self.rec)
        self.assertIn("Watching tonight", text)
        notes = json.loads((Path(self.tmp.name)
                            / "alive_notes.json").read_text())
        self.assertEqual(notes["prime"]["date"], "2026-12-08")
        self.assertEqual(notes["prime"]["recap_date"], "2026-12-07")


class TestCandleSaving(unittest.TestCase):
    """Live candle saving: append-only JSONL of new closed bars,
    deduped by bar time, forming bar saved only once closed, never
    crashing the watcher; the file is synced to the data repo."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["DATA_DIR"] = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("DATA_DIR", None)

    def _bars(self, n, start="2026-12-04T18:00:00+07:00", price=3600.0):
        t0 = w.parse_dt(start)
        return [{"time": t0 + timedelta(minutes=15 * i),
                 "open": price, "high": price + 1.0,
                 "low": price - 1.0, "close": price + 0.5,
                 "volume": 100.0 + i} for i in range(n)]

    def _read_saved(self):
        p = Path(self.tmp.name) / "xauusd_m15_candles.jsonl"
        if not p.exists():
            return []
        out = []
        for line in p.read_text().splitlines():
            if not line.strip():
                continue
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out

    def test_overlapping_fetches_append_only_new_bars(self):
        run1 = self._bars(120)
        # Last bar still forming: 119 closed bars appended.
        self.assertEqual(w.save_candles(run1), 119)
        saved = self._read_saved()
        self.assertEqual(len(saved), 119)
        # Second run fetches the same window shifted by one bar.
        run2 = self._bars(120, start="2026-12-04T18:15:00+07:00")
        self.assertEqual(w.save_candles(run2), 1)  # only the new bar
        saved = self._read_saved()
        self.assertEqual(len(saved), 120)
        times = [s["time"] for s in saved]
        self.assertEqual(len(set(times)), 120, "duplicate bar times saved")
        # Every line parses and fields match the fetched bars.
        self.assertEqual(saved[-1]["close"], 3600.5)
        self.assertEqual(saved[-1]["volume"], 100.0 + 118)
        for s in saved:
            for k in ("open", "high", "low", "close", "volume"):
                self.assertIsInstance(s[k], float, f"{k} not a float")

    def test_forming_bar_saved_once_closed(self):
        run1 = self._bars(5)
        w.save_candles(run1)
        saved = self._read_saved()
        self.assertEqual(len(saved), 4)
        self.assertNotIn(w.fmt_dt(run1[-1]["time"]),
                         [s["time"] for s in saved])
        # Next fetch includes the old forming bar as closed.
        run2 = self._bars(6)
        self.assertEqual(w.save_candles(run2), 1)
        saved = self._read_saved()
        self.assertEqual(len(saved), 5)
        self.assertIn(w.fmt_dt(run1[-1]["time"]),
                      [s["time"] for s in saved])

    def test_missing_file_starts_cleanly(self):
        p = Path(self.tmp.name) / "xauusd_m15_candles.jsonl"
        self.assertFalse(p.exists())
        self.assertEqual(w.save_candles(self._bars(10)), 9)
        self.assertEqual(len(self._read_saved()), 9)

    def test_corrupt_last_line_does_not_crash_or_duplicate(self):
        w.save_candles(self._bars(10))  # saves 9 (t0..t8)
        p = Path(self.tmp.name) / "xauusd_m15_candles.jsonl"
        with open(p, "a") as f:
            f.write("{corrupt json line\n")
        # Next fetch overlaps the saved window; must not crash and
        # must not re-append the already-saved bars.
        n = w.save_candles(self._bars(11))  # t0..t10, closed t0..t9
        self.assertEqual(n, 1)  # only t9 is new
        saved = self._read_saved()  # skips the corrupt line
        self.assertEqual(len(saved), 10)
        times = [s["time"] for s in saved]
        self.assertEqual(len(set(times)), 10)

    def test_corrupt_whole_file_starts_fresh(self):
        p = Path(self.tmp.name) / "xauusd_m15_candles.jsonl"
        p.write_text("{bad\n{also bad\n")
        self.assertEqual(w.save_candles(self._bars(5)), 4)
        self.assertEqual(len(self._read_saved()), 4)

    def test_main_hook_saves_candles_on_fetch(self):
        # End-to-end of the hook: main() fetches (mocked, no network)
        # and the candles file gets the closed bars.
        bars = self._bars(120)
        orig_fetch = w.fetch_candles
        w.fetch_candles = lambda: bars
        try:
            rc = w.main(["--chat-id", "7989720061", "--dry-run", "--force"])
        finally:
            w.fetch_candles = orig_fetch
        self.assertEqual(rc, 0)
        saved = self._read_saved()
        self.assertEqual(len(saved), 120,
                         "main() did not save fetched bars")

    def test_sync_includes_candles(self):
        from sync import build_snapshot
        p = Path(self.tmp.name)
        (p / "demo_state.json").write_text(json.dumps(
            {"last_bar": None, "pending": None, "active": None}))
        (p / "xauusd_m15_candles.jsonl").write_text(
            json.dumps({"time": "2026-12-10 20:00:00+07:00",
                        "open": 3790.0, "high": 3792.0, "low": 3788.0,
                        "close": 3791.0, "volume": 1234.0}) + "\n")
        snap = build_snapshot(p)
        self.assertIn("xauusd_m15_candles.jsonl", snap["files"])
        self.assertNotIn("SECRET", json.dumps(snap))



class TestParallelAsia(unittest.TestCase):
    """Parallel Asia strategy (2026-12-11): same rule, 07:00-16:00
    entries, Prime claims first, shared one-position slot, separate
    tagged tracking. Prime behavior must be unchanged."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["DATA_DIR"] = self.tmp.name
        w.usd_bias = lambda: (0, None)

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("DATA_DIR", None)
        w.usd_bias = lambda: (0, None)

    def _events(self):
        p = Path(self.tmp.name) / "demo_paper_trades.jsonl"
        if not p.exists():
            return []
        return [json.loads(l) for l in p.read_text().splitlines() if l.strip()]

    def _journal(self):
        p = Path(self.tmp.name) / "trade_journal.jsonl"
        if not p.exists():
            return []
        return [json.loads(l) for l in p.read_text().splitlines() if l.strip()]

    def _run(self, after_closes, breakout_at, now_at, state=None):
        """40 flat bars, then after_closes starting with the breakout
        bar at breakout_at. Returns (state, stdout, ind)."""
        import io
        from contextlib import redirect_stdout
        closes = [3600.0] * 40 + list(after_closes)
        t0 = w.parse_dt(breakout_at) - timedelta(hours=10)
        bars, price = [], 3600.0
        for i, c in enumerate(closes):
            bars.append({"time": t0 + timedelta(minutes=15 * i),
                         "open": price, "high": max(price, c) + 1.0,
                         "low": min(price, c) - 1.0, "close": c})
            price = c
        ind = w.compute_indicators(bars)
        if state is None:
            state = {"last_bar": w.fmt_dt(ind[39]["time"]),
                     "pending": None, "active": None}
        buf = io.StringIO()
        with redirect_stdout(buf):
            w.advance_state(ind, state, w.parse_dt(now_at),
                            "7989720061", True)
        return state, buf.getvalue(), ind

    def _hand(self, specs):
        """Hand-built indicator bars: (time, open, high, low, close)."""
        return [{"time": w.parse_dt(t), "open": o, "high": h, "low": l,
                 "close": c, "upper": 3601.0, "lower": 3599.0,
                 "atr": 5.0} for t, o, h, l, c in specs]

    def _hand_run(self, specs, state, now_at):
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            w.advance_state(self._hand(specs), state,
                            w.parse_dt(now_at), "7989720061", True)
        return buf.getvalue()

    @staticmethod
    def _slot(pending=None, active=None):
        return {"pending": pending, "active": active}

    def test_asia_setup_entry_exit_tagged(self):
        state, out, _ind = self._run(
            [3620.0, 3600.5, 3610.0, 3620.0, 3630.0],
            "2026-12-07T10:00:00+07:00", "2026-12-07T10:45:45+07:00")
        events = self._events()
        self.assertEqual([e["type"] for e in events],
                         ["setup", "entry", "exit"])
        self.assertTrue(all(e["strategy"] == "asia" for e in events))
        self.assertIn("🟡 ASIA · 👀 BREAKOUT", out)
        self.assertIn("🟡 ASIA · 🧪 ENTRY", out)
        self.assertNotIn("🟢 PRIME", out)
        journal = self._journal()
        self.assertTrue(journal)
        self.assertTrue(all(e["strategy"] == "asia" for e in journal))
        self.assertEqual(state["strategies"]["asia"]["active"], [])
        self.assertIsNone(state["strategies"]["prime"]["pending"])

    def test_asia_dollar_filter_block(self):
        w.usd_bias = lambda: (-1, None)  # shorts only
        state, out, _ind = self._run(
            [3620.0, 3600.5, 3610.0],
            "2026-12-07T10:00:00+07:00", "2026-12-07T12:00:00+07:00")
        blocked = [e for e in self._events() if e["type"] == "blocked"]
        self.assertEqual(len(blocked), 1)
        self.assertEqual(blocked[0]["strategy"], "asia")
        self.assertEqual(blocked[0]["reason"], "usd_bias")
        self.assertIn("🟡 ASIA · ⛔ NO TRADE", out)
        self.assertNotIn("ENTRY", out)
        self.assertIsNone(state["strategies"]["asia"]["pending"])

    def test_asia_touch_outside_session_no_trade(self):
        # 05:00 breakout: window reaches Asia (07:00) but not prime,
        # so Asia claims it; a 05:15 touch is outside Asia hours.
        state, out, _ind = self._run(
            [3620.0, 3600.5, 3610.0],
            "2026-12-07T05:00:00+07:00", "2026-12-07T08:00:00+07:00")
        events = self._events()
        self.assertEqual(events[0]["type"], "setup")
        self.assertEqual(events[0]["strategy"], "asia")
        outside = [e for e in events if e["type"] == "retest_outside_prime"]
        self.assertEqual(len(outside), 1)
        self.assertEqual(outside[0]["strategy"], "asia")
        self.assertIn("touched outside Asia hours", out)
        self.assertIn("outside 07:00–16:00", out)
        self.assertNotIn("ENTRY", out)
        self.assertIsNone(state["strategies"]["asia"]["pending"])

    def test_prime_claims_1500_breakout_unchanged(self):
        # Follow-on bars stay below the new Donchian upper so no
        # second breakout forms (Asia would claim that one while
        # Prime is pending -- see test_asia_claims_when_prime_busy).
        state, out, _ind = self._run(
            [3620.0, 3615.0, 3615.0],
            "2026-12-07T15:00:00+07:00", "2026-12-07T16:00:00+07:00")
        setups = [e for e in self._events() if e["type"] == "setup"]
        self.assertEqual(len(setups), 1)
        self.assertEqual(setups[0]["strategy"], "prime")
        self.assertIn("🟢 PRIME · 👀 BREAKOUT", out)
        self.assertIsNotNone(state["strategies"]["prime"]["pending"])
        self.assertIsNone(state["strategies"]["asia"]["pending"])

    def test_asia_claims_when_prime_busy(self):
        # Prime already has a pending; a 15:30 breakout (window
        # reaches both sessions) falls to Asia.
        t0 = w.parse_dt("2026-12-07T15:30:00+07:00") - timedelta(hours=10)
        state = {
            "last_bar": w.fmt_dt(t0 + timedelta(minutes=15 * 39)),
            "strategies": {
                "prime": self._slot(pending={
                    "dir": 1, "strategy": "prime", "level": 3500.0,
                    "atr": 5.0,
                    "signal_time": "2026-12-07 14:00:00+07:00",
                    "deadline": "2026-12-07 17:00:00+07:00",
                    "disp_atr": None}),
                "asia": self._slot(),
            },
        }
        state, out, _ind = self._run(
            [3620.0, 3630.0, 3630.0],
            "2026-12-07T15:30:00+07:00", "2026-12-07T16:30:00+07:00",
            state=state)
        setups = [e for e in self._events() if e["type"] == "setup"]
        self.assertEqual(len(setups), 1)
        self.assertEqual(setups[0]["strategy"], "asia")
        self.assertIsNotNone(state["strategies"]["prime"]["pending"])
        self.assertIsNotNone(state["strategies"]["asia"]["pending"])

    def test_window_reaches_session(self):
        prime, asia = w.STRATEGIES["prime"], w.STRATEGIES["asia"]
        at = lambda h, m=0: w.parse_dt(
            f"2026-12-07T{h:02d}:{m:02d}:00+07:00")
        self.assertTrue(w.window_reaches_session(at(15), prime))
        self.assertFalse(w.window_reaches_session(at(14, 45), prime))
        self.assertTrue(w.window_reaches_session(at(4), asia))
        self.assertFalse(w.window_reaches_session(at(3, 45), asia))
        self.assertFalse(w.window_reaches_session(at(15, 45), asia))
        self.assertFalse(w.window_reaches_session(at(2), prime))
        self.assertFalse(w.window_reaches_session(at(2), asia))

    def test_multi_asia_active_does_not_block_prime_entry(self):
        state = {
            "last_bar": "2026-12-07 17:45:00+07:00",
            "strategies": {
                "prime": self._slot(pending={
                    "dir": 1, "strategy": "prime", "level": 3601.0,
                    "atr": 5.0,
                    "signal_time": "2026-12-07 17:45:00+07:00",
                    "deadline": "2026-12-07 20:45:00+07:00",
                    "disp_atr": None}),
                "asia": self._slot(active={
                    "dir": 1, "strategy": "asia", "entry": 3550.0,
                    "stop": 3500.0, "target": 3700.0, "stop_dist": 50.0,
                    "entry_time": "2026-12-07 09:00:00+07:00",
                    "bars_held": 1, "ctx": None}),
            },
        }
        out = self._hand_run([
            ("2026-12-07T17:45:00+07:00", 3600, 3601, 3599, 3600),
            ("2026-12-07T18:00:00+07:00", 3610, 3611, 3599.5, 3600.5),
            ("2026-12-07T18:15:00+07:00", 3600, 3601, 3599, 3600),
        ], state, "2026-12-07T18:30:00+07:00")
        blocked = [e for e in self._events() if e["type"] == "blocked"]
        self.assertEqual(blocked, [])
        self.assertIn("ENTRY", out)
        self.assertEqual(len(state["strategies"]["prime"]["active"]), 1)
        self.assertEqual(len(state["strategies"]["asia"]["active"]), 1)

    def test_multi_prime_active_does_not_block_asia_entry(self):
        state = {
            "last_bar": "2026-12-07 09:45:00+07:00",
            "strategies": {
                "prime": self._slot(active={
                    "dir": 1, "strategy": "prime", "entry": 3550.0,
                    "stop": 3500.0, "target": 3700.0, "stop_dist": 50.0,
                    "entry_time": "2026-12-06 20:00:00+07:00",
                    "bars_held": 1, "ctx": None}),
                "asia": self._slot(pending={
                    "dir": 1, "strategy": "asia", "level": 3601.0,
                    "atr": 5.0,
                    "signal_time": "2026-12-07 09:45:00+07:00",
                    "deadline": "2026-12-07 12:45:00+07:00",
                    "disp_atr": None}),
            },
        }
        out = self._hand_run([
            ("2026-12-07T09:45:00+07:00", 3600, 3601, 3599, 3600),
            ("2026-12-07T10:00:00+07:00", 3610, 3611, 3599.5, 3600.5),
            ("2026-12-07T10:15:00+07:00", 3600, 3601, 3599, 3600),
        ], state, "2026-12-07T10:30:00+07:00")
        blocked = [e for e in self._events() if e["type"] == "blocked"]
        self.assertEqual(blocked, [])
        self.assertIn("ENTRY", out)
        self.assertEqual(len(state["strategies"]["asia"]["active"]), 1)
        self.assertEqual(len(state["strategies"]["prime"]["active"]), 1)

    def test_same_bar_exit_frees_slot(self):
        state = {
            "last_bar": "2026-12-07 17:45:00+07:00",
            "strategies": {
                "prime": self._slot(pending={
                    "dir": 1, "strategy": "prime", "level": 3601.0,
                    "atr": 5.0,
                    "signal_time": "2026-12-07 17:45:00+07:00",
                    "deadline": "2026-12-07 20:45:00+07:00",
                    "disp_atr": None}),
                "asia": self._slot(active={
                    "dir": 1, "strategy": "asia", "entry": 3600.0,
                    "stop": 3590.0, "target": 3650.0, "stop_dist": 10.0,
                    "entry_time": "2026-12-07 15:00:00+07:00",
                    "bars_held": 1, "ctx": None}),
            },
        }
        out = self._hand_run([
            ("2026-12-07T17:45:00+07:00", 3600, 3601, 3599, 3600),
            # Asia stop hit and Prime retest touch on the same bar.
            ("2026-12-07T18:00:00+07:00", 3605, 3606, 3589, 3600.5),
            ("2026-12-07T18:15:00+07:00", 3600, 3601, 3599, 3600),
        ], state, "2026-12-07T18:30:00+07:00")
        types = [(e["type"], e["strategy"]) for e in self._events()]
        self.assertIn(("exit", "asia"), types)
        self.assertIn(("entry", "prime"), types)
        self.assertNotIn("slot_occupied",
                         [e.get("reason") for e in self._events()])
        self.assertTrue(state["strategies"]["prime"]["active"])
        self.assertEqual(state["strategies"]["asia"]["active"], [])

    def test_old_format_state_migration(self):
        p = Path(self.tmp.name) / "demo_state.json"
        pending = {"dir": 1, "level": 3735.21, "atr": 8.36,
                   "signal_time": "2026-12-11 18:30:00+07:00",
                   "deadline": "2026-12-11 21:30:00+07:00",
                   "disp_atr": 1.2}
        active = {"dir": -1, "entry": 3700.0, "stop": 3710.0,
                  "target": 3675.0, "stop_dist": 10.0,
                  "entry_time": "2026-12-11 19:00:00+07:00",
                  "bars_held": 2, "ctx": None}
        p.write_text(json.dumps({"last_bar": "2026-12-11 19:30:00+07:00",
                                 "pending": pending, "active": active}))
        state = w.load_state()
        self.assertEqual(state["last_bar"], "2026-12-11 19:30:00+07:00")
        prime = state["strategies"]["prime"]
        self.assertEqual(prime["pending"]["level"], 3735.21)
        self.assertEqual(prime["active"][0]["entry"], 3700.0)
        self.assertEqual(prime["pending"]["strategy"], "prime")
        self.assertIsNone(state["strategies"]["asia"]["pending"])
        self.assertEqual(state["strategies"]["asia"]["active"], [])
        # Corrupt state fails open to a fresh state, no crash.
        p.write_text("{not json")
        state = w.load_state()
        self.assertIsNone(state["last_bar"])
        self.assertEqual(state["strategies"]["prime"]["active"], [])

    def test_old_shape_active_exits_as_prime(self):
        state = {"last_bar": "2026-12-07 17:45:00+07:00",
                 "pending": None,
                 "active": {"dir": 1, "entry": 3600.0, "stop": 3590.0,
                            "target": 3610.0, "stop_dist": 10.0,
                            "entry_time": "2026-12-07 17:00:00+07:00",
                            "bars_held": 0, "ctx": None}}
        self._hand_run([
            ("2026-12-07T17:45:00+07:00", 3600, 3601, 3599, 3600),
            ("2026-12-07T18:00:00+07:00", 3600, 3611, 3600, 3610),
            ("2026-12-07T18:15:00+07:00", 3600, 3601, 3599, 3600),
        ], state, "2026-12-07T18:30:00+07:00")
        exits = [e for e in self._events() if e["type"] == "exit"]
        self.assertEqual(len(exits), 1)
        self.assertEqual(exits[0]["strategy"], "prime")
        # Original trade gone (a fresh setup may have entered after
        # it -- multi-position claims are not blocked by actives).
        self.assertNotIn(
            "2026-12-07 17:00:00+07:00",
            [a["entry_time"]
             for a in state["strategies"]["prime"]["active"]])

    def test_catchup_replay_no_double_alert_or_entry(self):
        state, out1, ind = self._run(
            [3620.0, 3600.5, 3610.0, 3620.0, 3630.0],
            "2026-12-07T10:00:00+07:00", "2026-12-07T12:00:00+07:00")
        n_events = len(self._events())
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            _s, processed = w.advance_state(
                ind, state, w.parse_dt("2026-12-07T12:15:00+07:00"),
                "7989720061", True)
        self.assertEqual(processed, 0)
        self.assertEqual(len(self._events()), n_events)
        self.assertNotIn("ENTRY", buf.getvalue())

    def test_combined_daily_cap_counts_both_strategies(self):
        sys.path.insert(0, str(HERE / "risk_gate"))
        from check import check as gate_check
        logp = Path(self.tmp.name) / "demo_paper_trades.jsonl"

        def write_log(entries):
            lines = []
            for strat, t in entries:
                lines.append(json.dumps(
                    {"type": "entry", "strategy": strat, "time": t,
                     "side": "LONG", "entry": 3600.0}))
                lines.append(json.dumps(
                    {"type": "exit", "strategy": strat, "time": t,
                     "entry_time": t, "side": "LONG",
                     "outcome": "target", "net_R": 0.1, "pnl_usd": 10}))
            logp.write_text("\n".join(lines) + "\n")

        order = {"symbol": "XAUUSD", "side": "buy", "volume": 0.2,
                 "entry": 3600.0, "stop": 3595.0, "target": 3612.5,
                 "time": "2026-12-07T12:00:00+07:00", "strategy": "asia"}
        # Two entries today (one per strategy): Asia order passes,
        # including the Asia session check.
        write_log([("asia", "2026-12-07 07:15:00+07:00"),
                   ("prime", "2026-12-07 08:00:00+07:00")])
        res = gate_check([order], {}, paper_log=str(logp),
                         today="2026-12-07")
        self.assertEqual(res["results"][0]["verdict"], "PASS",
                         res["results"][0]["reasons"])
        # Third entry today across strategies: combined cap blocks.
        write_log([("asia", "2026-12-07 07:15:00+07:00"),
                   ("prime", "2026-12-07 08:00:00+07:00"),
                   ("asia", "2026-12-07 10:00:00+07:00")])
        res = gate_check([order], {}, paper_log=str(logp),
                         today="2026-12-07")
        self.assertEqual(res["results"][0]["verdict"], "BLOCK")
        self.assertTrue(any("daily limit" in r
                            for r in res["results"][0]["reasons"]))
        # An untagged (Prime) order at midday is still session-blocked.
        prime_order = dict(order)
        del prime_order["strategy"]
        write_log([])
        res = gate_check([prime_order], {}, paper_log=str(logp),
                         today="2026-12-07")
        self.assertEqual(res["results"][0]["verdict"], "BLOCK")
        self.assertTrue(any("prime" in r
                            for r in res["results"][0]["reasons"]))

    def test_trader_exit_matching_by_strategy(self):
        import auto_trader as at
        logp = Path(self.tmp.name) / "demo_paper_trades.jsonl"
        t = "2026-12-07 10:00:00+07:00"
        logp.write_text("\n".join(json.dumps(e) for e in [
            {"type": "entry", "strategy": "prime", "time": t,
             "side": "LONG", "entry": 3600.0},
            {"type": "entry", "strategy": "asia", "time": t,
             "side": "LONG", "entry": 3600.0},
            {"type": "exit", "strategy": "prime", "time": t,
             "entry_time": t, "outcome": "target"},
            {"type": "exit", "strategy": "asia", "time": t,
             "entry_time": t, "outcome": "timeout"},
        ]) + "\n")
        self.assertEqual(at.latest_exit_for(logp, t, "asia")["outcome"],
                         "timeout")
        self.assertEqual(at.latest_exit_for(logp, t, "prime")["outcome"],
                         "target")
        filtered = at.filtered_paper_log(logp, t, "asia")
        try:
            kept = [json.loads(l)
                    for l in Path(filtered).read_text().splitlines()]
        finally:
            Path(filtered).unlink(missing_ok=True)
        kept_entries = [e for e in kept if e["type"] == "entry"]
        self.assertEqual(len(kept_entries), 1)
        self.assertEqual(kept_entries[0]["strategy"], "prime")
        # paper_actives accepts both state shapes.
        self.assertTrue(at.paper_actives(
            {"active": {"entry_time": t}})["prime"])
        actives = at.paper_actives({"strategies": {
            "prime": {"active": None},
            "asia": {"active": {"entry_time": t}}}})
        self.assertEqual(actives["prime"], [])
        self.assertEqual(len(actives["asia"]), 1)

    def test_digest_reports_strategies_separately(self):
        yesterday = (w.now_pp() - timedelta(days=1)).date()
        d = yesterday.isoformat()
        events = [
            {"type": "setup", "strategy": "asia",
             "time": f"{d} 10:00:00+07:00", "side": "LONG",
             "level": 3601.0, "atr": 5.0},
            {"type": "entry", "strategy": "asia",
             "time": f"{d} 10:15:00+07:00", "side": "LONG",
             "entry": 3600.5},
            {"type": "exit", "strategy": "asia",
             "time": f"{d} 11:00:00+07:00",
             "entry_time": f"{d} 10:15:00+07:00", "side": "LONG",
             "outcome": "stop", "net_R": -1.0, "pnl_usd": -100},
            {"type": "setup", "strategy": "prime",
             "time": f"{d} 20:00:00+07:00", "side": "LONG",
             "level": 3601.0, "atr": 5.0},
            {"type": "entry", "strategy": "prime",
             "time": f"{d} 20:15:00+07:00", "side": "LONG",
             "entry": 3600.5},
            {"type": "exit", "strategy": "prime",
             "time": f"{d} 21:00:00+07:00",
             "entry_time": f"{d} 20:15:00+07:00", "side": "LONG",
             "outcome": "target", "net_R": 1.0, "pnl_usd": 100},
        ]
        (Path(self.tmp.name) / "demo_paper_trades.jsonl").write_text(
            "\n".join(json.dumps(e) for e in events) + "\n")
        text = w.demo_digest_text(w.empty_state())
        self.assertIn("🟢 PRIME last session", text)
        self.assertIn("🟡 ASIA last session", text)
        self.assertIn("Combined last sessions: +0.00R", text)
        self.assertIn("🟢 PRIME: 1 trades", text)
        self.assertIn("🟡 ASIA: 1 trades", text)
        self.assertIn("Combined: 2 trades", text)
        # Gate counts Prime only, not the Asia experiment.
        self.assertIn("1/40 trades", text)
        self.assertIn("Target for real money (PRIME)", text)

    def test_asia_alive_notes(self):
        sent = []

        def rec(text, chat_id=None, dry_run=False):
            sent.append(text)
            return True

        mon7 = datetime(2026, 12, 7, 7, 0, tzinfo=w.PP)
        text = daemon.maybe_alive_notes(mon7, dry_run=False, send_fn=rec)
        self.assertIsNotNone(text)
        self.assertIn("🟡 ASIA", text)
        self.assertIn("Watching Asia session", text)
        self.assertIn("Asia 07:00", text)
        # Once only.
        self.assertIsNone(daemon.maybe_alive_notes(
            datetime(2026, 12, 7, 7, 15, tzinfo=w.PP),
            dry_run=False, send_fn=rec))
        # Quiet Asia session: watcher ran through 15:45, no events.
        (Path(self.tmp.name) / "demo_state.json").write_text(json.dumps(
            {"last_bar": "2026-12-07 15:45:00+07:00",
             "pending": None, "active": None}))
        (Path(self.tmp.name) / "demo_paper_trades.jsonl").write_text("")
        text = daemon.maybe_alive_notes(
            datetime(2026, 12, 7, 16, 30, tzinfo=w.PP),
            dry_run=False, send_fn=rec)
        self.assertIsNotNone(text)
        self.assertIn("🟡 ASIA", text)
        self.assertIn("No Asia setups today", text)
        self.assertIn("processed 36 bars", text)
        self.assertIsNone(daemon.maybe_alive_notes(
            datetime(2026, 12, 7, 16, 45, tzinfo=w.PP),
            dry_run=False, send_fn=rec))
        # Prime start note still fires the same evening.
        text = daemon.maybe_alive_notes(
            datetime(2026, 12, 7, 18, 0, tzinfo=w.PP),
            dry_run=False, send_fn=rec)
        self.assertIsNotNone(text)
        self.assertIn("🟢 PRIME", text)
        self.assertEqual(len(sent), 3)

    def test_trader_dry_run_asia_entry_tagged(self):
        # End-to-end trader pass (mocked client, dry-run): an Asia
        # paper entry passes the gate in Asia hours, is logged and
        # alerted with the Asia tag, and is not re-traded next run.
        import auto_trader as at
        import io
        from contextlib import redirect_stdout
        cfg = Path(self.tmp.name) / "config_demo.json"
        cfg.write_text(json.dumps({
            "account_id": "30000281018", "chat_id": 7989720061,
            "currency": "USD", "mode": "live", "risk_usd": 100,
            "symbol": "XAUUSD", "warn_balance_multiple": 10}))
        entry_time = "2026-12-07 10:00:00+07:00"
        (Path(self.tmp.name) / "demo_state.json").write_text(json.dumps({
            "last_bar": entry_time,
            "strategies": {
                "prime": {"pending": None, "active": None},
                "asia": {"pending": None, "active": {
                    "dir": 1, "strategy": "asia", "entry": 3600.0,
                    "stop": 3595.0, "target": 3612.5, "stop_dist": 5.0,
                    "entry_time": entry_time, "bars_held": 0,
                    "ctx": None}},
            }}))
        (Path(self.tmp.name) / "demo_paper_trades.jsonl").write_text(
            json.dumps({"type": "entry", "strategy": "asia",
                        "time": entry_time, "side": "LONG",
                        "entry": 3600.0, "stop": 3595.0,
                        "target": 3612.5, "lots": 0.2,
                        "level": 3601.0}) + "\n")

        class FakeClient:
            account_id = "30000281018"

            def __init__(self, creds=None):
                pass

            def get_snapshot(self):
                return 200, {"account_state": {"balance": "2000"},
                             "positions": []}

        orig_client, orig_creds = at.ExnessClient, at.load_credentials
        at.ExnessClient = FakeClient
        at.load_credentials = lambda p=None: {}
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = at.main(["--config", str(cfg), "--tag", "demo",
                              "--dry-run", "--print-only"])
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertIn("🟡 ASIA · 🤖 DRY-RUN would place LONG", out)
            tlog = [json.loads(l) for l in
                    (Path(self.tmp.name)
                     / "auto_trades_demo.jsonl").read_text().splitlines()]
            self.assertEqual(tlog[-1]["action"], "would_place")
            self.assertEqual(tlog[-1]["strategy"], "asia")
            tstate = json.loads((Path(self.tmp.name)
                                 / "trader_state_demo.json").read_text())
            self.assertEqual(tstate["last_entry_strategy"], "asia")
            self.assertEqual(tstate["last_entry_time"], entry_time)
            # Second run: same entry is seen, not re-traded.
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = at.main(["--config", str(cfg), "--tag", "demo",
                              "--dry-run", "--print-only"])
            self.assertEqual(rc, 0)
            self.assertIn("no new paper entry", buf.getvalue())
        finally:
            at.ExnessClient, at.load_credentials = orig_client, orig_creds

class TestMondayCatchUp(unittest.TestCase):
    """2026-12-14 regression: Monday fetch window held only Monday
    bars, Donchian undefined, last_bar froze at Friday close and
    Asia ran blind. Marker must advance past unevaluable bars, and
    backlog bars in a live batch must not claim setups."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["DATA_DIR"] = self.tmp.name
        w.usd_bias = lambda: (0, None)

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("DATA_DIR", None)

    def _ind(self, closes, start):
        t0 = w.parse_dt(start)
        bars, price = [], closes[0]
        for i, c in enumerate(closes):
            bars.append({"time": t0 + timedelta(minutes=15 * i),
                         "open": price, "high": max(price, c) + 1.0,
                         "low": min(price, c) - 1.0, "close": c})
            price = c
        return w.compute_indicators(bars)

    def test_none_indicator_bars_advance_last_bar(self):
        # Only 13 bars: Donchian(30) undefined for all of them.
        ind = self._ind([3600.0] * 13, "2026-12-14T06:00:00+07:00")
        state = {"last_bar": "2026-12-12 04:30:00+07:00",
                 "pending": None, "active": None}
        now = w.parse_dt("2026-12-14T09:30:00+07:00")
        w.advance_state(ind, state, now, "7989720061", True)
        # Last bar 09:00 closed 09:15 <= now; marker must reach it.
        self.assertEqual(state["last_bar"], w.fmt_dt(ind[-1]["time"]))

    def test_live_backlog_breakout_does_not_claim(self):
        # 40 flat + breakout + flat tail; breakout bar is >1h before
        # `now` while the newest bar is fresh (live catch-up batch).
        closes = [3600.0] * 40 + [3620.0] + [3610.0] * 8
        ind = self._ind(closes, "2026-12-14T00:00:00+07:00")
        state = {"last_bar": w.fmt_dt(ind[39]["time"]),
                 "pending": None, "active": None}
        now = ind[-1]["time"] + timedelta(minutes=10)
        w.advance_state(ind, state, now, "7989720061", True)
        slots = state["strategies"]
        self.assertIsNone(slots["prime"]["pending"])
        self.assertIsNone(slots["asia"]["pending"])
        self.assertEqual(state["last_bar"], w.fmt_dt(ind[-2]["time"]))


class TestAsiaBreakevenLock(unittest.TestCase):
    """Asia-only breakeven+lock experiment (2026-12-14, Naomi
    approved): +2R wick arms stop at entry+0.2R from next bar,
    shadow counterfactual after a breakeven_lock exit. Prime must
    never arm. Hand bars use a wide Donchian band so no setup
    claims interfere; entry 3600, stop_dist 10 (stop 3590 long /
    3610 short, target 3625 / 3575, lock 3602 / 3598)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["DATA_DIR"] = self.tmp.name
        w.usd_bias = lambda: (0, None)

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("DATA_DIR", None)

    def _events(self):
        p = Path(self.tmp.name) / "demo_paper_trades.jsonl"
        if not p.exists():
            return []
        return [json.loads(l) for l in p.read_text().splitlines() if l.strip()]

    def _journal(self):
        p = Path(self.tmp.name) / "trade_journal.jsonl"
        if not p.exists():
            return []
        return [json.loads(l) for l in p.read_text().splitlines() if l.strip()]

    @staticmethod
    def _active(tag="asia", direction=1, bars_held=0, with_be=True):
        a = {"dir": direction, "strategy": tag, "entry": 3600.0,
             "stop": 3600.0 - direction * 10.0,
             "target": 3600.0 + direction * 25.0,
             "stop_dist": 10.0,
             "entry_time": "2026-12-15 10:00:00+07:00",
             "bars_held": bars_held, "ctx": None}
        if with_be and tag == "asia":
            a["be_armed"] = False
            a["be_stop"] = None
        return a

    def _state(self, active, tag="asia"):
        slots = {t: {"pending": None, "active": None}
                 for t in ("prime", "asia")}
        slots[tag]["active"] = active
        return {"last_bar": "2026-12-15 10:00:00+07:00",
                "strategies": slots, "shadow": []}

    def _run(self, specs, state, now_at="2026-12-15T12:00:00+07:00"):
        """specs: (time, open, high, low, close); a forming tail bar
        is appended (advance_state only processes closed bars)."""
        import io
        from contextlib import redirect_stdout
        bars = [{"time": w.parse_dt(t), "open": o, "high": h, "low": l,
                 "close": c, "upper": 9999.0, "lower": 0.0, "atr": 5.0}
                for t, o, h, l, c in specs]
        last = bars[-1]
        bars.append({**last, "time": last["time"] + timedelta(minutes=15)})
        buf = io.StringIO()
        with redirect_stdout(buf):
            w.advance_state(bars, state, w.parse_dt(now_at),
                            "7989720061", True)
        return buf.getvalue()

    ARM_BAR = ("2026-12-15T10:15:00+07:00", 3600.0, 3621.0, 3599.0, 3615.0)
    LOCK_BAR = ("2026-12-15T10:30:00+07:00", 3610.0, 3612.0, 3601.0, 3605.0)

    def test_asia_arms_and_exits_at_lock_shadow_to_target(self):
        state = self._state(self._active())
        out = self._run([self.ARM_BAR, self.LOCK_BAR,
                         ("2026-12-15T10:45:00+07:00", 3605.0, 3626.0,
                          3600.0, 3624.0)], state)
        events = self._events()
        self.assertEqual([e["type"] for e in events],
                         ["be_armed", "exit", "shadow_exit"])
        arm, ex, sh = events
        self.assertEqual(arm["strategy"], "asia")
        self.assertEqual(arm["be_stop"], 3602.0)
        self.assertEqual(arm["trigger_time"], "2026-12-15 10:15:00+07:00")
        self.assertEqual(ex["outcome"], "breakeven_lock")
        self.assertEqual(ex["exit_price"], 3602.0)
        self.assertEqual(ex["net_R"], 0.17)  # +0.2R - 0.30/10 cost
        self.assertEqual(ex["pnl_usd"], 17)
        self.assertEqual(sh["outcome"], "target")
        self.assertEqual(sh["net_R"], 2.47)
        self.assertEqual(sh["entry_time"], "2026-12-15 10:00:00+07:00")
        self.assertIn("🟡 ASIA · 🔒 Breakeven+lock armed", out)
        self.assertIn("locked profit exit", out)
        self.assertEqual(state["strategies"]["asia"]["active"], [])
        self.assertEqual(state["shadow"], [])
        self.assertEqual([e["type"] for e in self._journal()],
                         ["be_armed", "exit", "shadow_exit"])

    def test_arming_bar_both_touch_original_stop_exits_no_arm(self):
        state = self._state(self._active())
        self._run([("2026-12-15T10:15:00+07:00", 3600.0, 3621.0,
                    3589.0, 3600.0)], state)
        events = self._events()
        self.assertEqual([e["type"] for e in events], ["exit"])
        self.assertEqual(events[0]["outcome"], "stop")
        self.assertEqual(events[0]["net_R"], -1.03)
        self.assertEqual(state["shadow"], [])

    def test_target_before_arm_is_target_no_shadow(self):
        state = self._state(self._active())
        self._run([("2026-12-15T10:15:00+07:00", 3600.0, 3626.0,
                    3599.0, 3624.0)], state)
        events = self._events()
        self.assertEqual([e["type"] for e in events], ["exit"])
        self.assertEqual(events[0]["outcome"], "target")
        self.assertEqual(state["shadow"], [])

    def test_armed_then_target_is_target_no_shadow(self):
        state = self._state(self._active())
        self._run([self.ARM_BAR,
                   ("2026-12-15T10:30:00+07:00", 3615.0, 3626.0,
                    3610.0, 3624.0)], state)
        events = self._events()
        self.assertEqual([e["type"] for e in events], ["be_armed", "exit"])
        self.assertEqual(events[1]["outcome"], "target")
        self.assertEqual(events[1]["net_R"], 2.47)
        self.assertEqual(state["shadow"], [])

    def test_prime_never_arms_same_path(self):
        state = self._state(self._active(tag="prime"), tag="prime")
        out = self._run([self.ARM_BAR, self.LOCK_BAR,
                         ("2026-12-15T10:45:00+07:00", 3605.0, 3608.0,
                          3589.0, 3592.0)], state)
        events = self._events()
        self.assertEqual([e["type"] for e in events], ["exit"])
        self.assertEqual(events[0]["strategy"], "prime")
        self.assertEqual(events[0]["outcome"], "stop")
        self.assertNotIn("Breakeven", out)
        self.assertEqual(state["shadow"], [])

    def test_short_arms_and_exits_at_lock(self):
        state = self._state(self._active(direction=-1))
        self._run([("2026-12-15T10:15:00+07:00", 3600.0, 3601.0,
                    3579.0, 3585.0),
                   ("2026-12-15T10:30:00+07:00", 3590.0, 3599.0,
                    3588.0, 3595.0)], state)
        events = self._events()
        self.assertEqual([e["type"] for e in events], ["be_armed", "exit"])
        self.assertEqual(events[0]["be_stop"], 3598.0)
        self.assertEqual(events[1]["outcome"], "breakeven_lock")
        self.assertEqual(events[1]["exit_price"], 3598.0)
        self.assertEqual(events[1]["net_R"], 0.17)
        self.assertEqual(len(state["shadow"]), 1)

    def test_shadow_to_stop_and_no_timeout(self):
        # Shadow to original stop.
        state = self._state(self._active())
        self._run([self.ARM_BAR, self.LOCK_BAR,
                   ("2026-12-15T10:45:00+07:00", 3605.0, 3608.0,
                    3589.0, 3592.0)], state)
        sh = [e for e in self._events() if e["type"] == "shadow_exit"]
        self.assertEqual(len(sh), 1)
        self.assertEqual(sh[0]["outcome"], "stop")
        self.assertEqual(sh[0]["net_R"], -1.03)
        # Shadow has NO timeout (removed 2026-12-18): past bar 20
        # it stays open, then exits on target.
        state = self._state(self._active(bars_held=25))
        self._run([self.ARM_BAR, self.LOCK_BAR,
                   ("2026-12-15T10:45:00+07:00", 3605.0, 3612.0,
                    3603.0, 3610.0)], state)
        sh = [e for e in self._events() if e["type"] == "shadow_exit"]
        self.assertEqual(len(sh), 1)  # only the stop shadow above
        self.assertEqual(len(state["shadow"]), 1)
        self._run([("2026-12-15T11:00:00+07:00", 3610.0, 3626.0,
                    3605.0, 3624.0)], state)
        sh = [e for e in self._events() if e["type"] == "shadow_exit"]
        self.assertEqual(len(sh), 2)
        self.assertEqual(sh[1]["outcome"], "target")
        self.assertEqual(state["shadow"], [])

    def test_no_timeout_trade_stays_open_past_20_then_target(self):
        # Prime (no BE): bars_held already 25, quiet bar -> still
        # open, no exit; target bar after 20 -> target exit.
        state = self._state(self._active(tag="prime", bars_held=25),
                            tag="prime")
        self._run([("2026-12-15T10:15:00+07:00", 3600.0, 3610.0,
                    3595.0, 3605.0)], state)
        self.assertEqual(self._events(), [])
        self.assertTrue(state["strategies"]["prime"]["active"])
        self._run([("2026-12-15T10:30:00+07:00", 3605.0, 3626.0,
                    3600.0, 3624.0)], state)
        events = self._events()
        self.assertEqual([e["type"] for e in events], ["exit"])
        self.assertEqual(events[0]["outcome"], "target")
        self.assertEqual(state["strategies"]["prime"]["active"], [])

    def test_no_timeout_stop_after_20_and_be_still_arms_late(self):
        # Asia: quiet past 20 stays open; +2R wick after bar 20
        # still arms the lock; lock exit still fires.
        state = self._state(self._active(bars_held=30))
        self._run([("2026-12-15T10:15:00+07:00", 3600.0, 3610.0,
                    3595.0, 3605.0)], state)
        self.assertEqual(self._events(), [])
        self.assertTrue(state["strategies"]["asia"]["active"])
        self._run([("2026-12-15T10:45:00+07:00", 3605.0, 3621.0,
                    3600.0, 3615.0),
                   ("2026-12-15T11:00:00+07:00", 3610.0, 3612.0,
                    3601.0, 3605.0)], state)
        events = self._events()
        self.assertEqual([e["type"] for e in events],
                         ["be_armed", "exit"])
        self.assertEqual(events[1]["outcome"], "breakeven_lock")
        self.assertEqual(len(state["shadow"]), 1)
        # Stop after 20 (Prime): full stop exit, no timeout.
        state = self._state(self._active(tag="prime", bars_held=40),
                            tag="prime")
        self._run([("2026-12-15T11:15:00+07:00", 3600.0, 3605.0,
                    3589.0, 3592.0)], state)
        events = [e for e in self._events()
                  if e["type"] == "exit"]
        self.assertEqual(events[-1]["outcome"], "stop")

    def test_shadow_survives_save_load(self):
        state = self._state(self._active())
        self._run([self.ARM_BAR, self.LOCK_BAR], state)
        self.assertEqual(len(state["shadow"]), 1)
        w.save_state(state)
        loaded = w.load_state()
        self.assertEqual(len(loaded["shadow"]), 1)
        self.assertEqual(loaded["shadow"][0]["entry_time"],
                         "2026-12-15 10:00:00+07:00")
        self._run([("2026-12-15T10:45:00+07:00", 3605.0, 3626.0,
                    3600.0, 3624.0)], loaded)
        sh = [e for e in self._events() if e["type"] == "shadow_exit"]
        self.assertEqual(len(sh), 1)
        self.assertEqual(sh[0]["outcome"], "target")
        self.assertEqual(loaded["shadow"], [])

    def test_old_state_migration(self):
        # Pre-experiment strategies shape: no shadow, Asia active
        # without be fields; Prime active gains no new fields.
        state = {"last_bar": "2026-12-15 10:00:00+07:00",
                 "strategies": {
                     "prime": {"pending": None,
                               "active": self._active(tag="prime")},
                     "asia": {"pending": None,
                              "active": self._active(with_be=False)}}}
        w.normalize_state(state)
        self.assertEqual(state["shadow"], [])
        asia = state["strategies"]["asia"]["active"][0]
        self.assertFalse(asia["be_armed"])
        self.assertIsNone(asia["be_stop"])
        self.assertNotIn("be_armed",
                         state["strategies"]["prime"]["active"])
        # Old-format top-level shape still maps to Prime.
        old = {"last_bar": None, "pending": None,
               "active": self._active(tag="prime")}
        w.normalize_state(old)
        self.assertEqual(old["shadow"], [])
        self.assertTrue(old["strategies"]["prime"]["active"])

    def test_recap_ignores_be_armed_and_shadow_exit(self):
        p = Path(self.tmp.name) / "demo_paper_trades.jsonl"
        rows = [
            {"type": "setup", "strategy": "asia",
             "time": "2026-12-15 09:45:00+07:00", "side": "LONG",
             "level": 3599.0, "atr": 10.0},
            {"type": "entry", "strategy": "asia",
             "time": "2026-12-15 10:00:00+07:00", "side": "LONG",
             "entry": 3600.0, "stop": 3590.0, "target": 3625.0,
             "lots": 0.1, "level": 3599.0},
            {"type": "be_armed", "strategy": "asia",
             "time": "2026-12-15 10:15:00+07:00", "side": "LONG",
             "entry": 3600.0, "be_stop": 3602.0},
            {"type": "exit", "strategy": "asia",
             "time": "2026-12-15 10:30:00+07:00", "side": "LONG",
             "outcome": "breakeven_lock", "exit_price": 3602.0,
             "net_R": 0.17, "pnl_usd": 17, "entry": 3600.0,
             "entry_time": "2026-12-15 10:00:00+07:00"},
            {"type": "shadow_exit", "strategy": "asia",
             "time": "2026-12-15 10:45:00+07:00", "side": "LONG",
             "outcome": "target", "exit_price": 3625.0,
             "net_R": 2.47, "pnl_usd": 247, "entry": 3600.0,
             "entry_time": "2026-12-15 10:00:00+07:00"},
        ]
        p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        from datetime import date
        text = daemon.session_recap_text("asia", date(2026, 12, 15))
        self.assertIn("Setups: 1 · Trades: 1 · Blocked: 0", text)
        self.assertIn("locked profit", text)
        self.assertIn("Net: +0.17R (+17$)", text)
        self.assertNotIn("2.47", text)
        # Alive-note event count also ignores the new types.
        self.assertEqual(daemon.count_asia_events(date(2026, 12, 15)), 3)

    def test_trader_latest_exit_ignores_shadow(self):
        import auto_trader as at
        p = Path(self.tmp.name) / "demo_paper_trades.jsonl"
        rows = [
            {"type": "exit", "strategy": "asia",
             "time": "2026-12-15 10:30:00+07:00",
             "outcome": "breakeven_lock",
             "entry_time": "2026-12-15 10:00:00+07:00"},
            {"type": "shadow_exit", "strategy": "asia",
             "time": "2026-12-15 10:45:00+07:00",
             "outcome": "target",
             "entry_time": "2026-12-15 10:00:00+07:00"},
        ]
        p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        ex = at.latest_exit_for(p, "2026-12-15 10:00:00+07:00", "asia")
        self.assertEqual(ex["outcome"], "breakeven_lock")


class TestStopMovement(unittest.TestCase):
    """Real Exness stop movement for the Asia breakeven+lock
    (2026-12-14): PATCH the attached sltp order, TP preserved,
    verified via snapshot, API-close fallback kept. Fake clients
    only -- no network, no orders."""

    def _client(self, snapshot):
        import exness_client as ec
        c = ec.ExnessClient(creds={
            "api_key": "test", "private_key": "00" * 64,
            "account_id": "30000281018",
            "gateway": "https://api.exness.com"})
        c.get_snapshot = lambda: (200, snapshot)
        calls = []
        c._request_ap = lambda method, path, body=None, \
            idempotency_key="": (calls.append(
                (method, path, body, idempotency_key)) or (202, {"ok": 1}))
        return c, calls

    def _snap(self, stop="3697.680", tp="3668.910"):
        return {"positions": [{"position_id": 27731687}],
                "orders": [{"order_type": "sltp", "order_id": 56392172,
                            "position_id": 27731687, "price": "0",
                            "stop_loss_price": stop,
                            "take_profit_price": tp,
                            "state": "placed", "volume": "0.12"}]}

    def test_modify_patches_sltp_both_fields_tp_preserved(self):
        c, calls = self._client(self._snap())
        res = c.modify_stop_loss(27731687, 3687.82,
                                 idempotency_key="be-lock-test")
        self.assertTrue(res["ok"])
        self.assertEqual(res["old_stop"], 3697.68)
        self.assertEqual(len(calls), 1)
        method, path, body, key = calls[0]
        self.assertEqual(method, "PATCH")
        self.assertEqual(
            path, "/v1/trading/accounts/30000281018/orders/56392172")
        self.assertEqual(body, {"stop_loss_price": "3687.820",
                                "take_profit_price": "3668.910"})
        self.assertEqual(key, "be-lock-test")

    def test_modify_missing_sltp_no_patch(self):
        c, calls = self._client({"positions": [], "orders": []})
        res = c.modify_stop_loss(999, 3687.82)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "sltp_order_not_found")
        self.assertEqual(calls, [])

    def test_modify_already_at_lock_skips_patch(self):
        c, calls = self._client(self._snap(stop="3687.820"))
        res = c.modify_stop_loss("27731687", 3687.82)
        self.assertTrue(res["ok"])
        self.assertTrue(res["already"])
        self.assertEqual(calls, [])

    # --- trader side ---
    def _fake_trader_client(self, modify_result, snap_stop="3687.820"):
        class Fake:
            def __init__(self):
                self.modify_calls = []
            def modify_stop_loss(self, position_id, new_stop,
                                 take_profit_price=None,
                                 idempotency_key=None):
                self.modify_calls.append(
                    (position_id, new_stop, take_profit_price,
                     idempotency_key))
                return modify_result
            def get_snapshot(self):
                return 200, {"orders": [{
                    "order_type": "sltp", "order_id": 1,
                    "position_id": "42", "stop_loss_price": snap_stop,
                    "take_profit_price": "3668.910"}]}
        return Fake()

    def _armed(self):
        open_pos = {"position_id": "42", "strategy": "asia",
                    "entry_time": "2026-12-15 10:00:00+07:00",
                    "side": "SHORT"}
        active = {"entry_time": open_pos["entry_time"],
                  "be_armed": True, "be_stop": 3687.82}
        return open_pos, active

    def test_trader_moves_stop_and_verifies(self):
        import auto_trader as at
        open_pos, active = self._armed()
        fake = self._fake_trader_client(
            {"ok": True, "old_stop": 3697.68,
             "take_profit_price": 3668.91, "already": False,
             "order_id": 1})
        logs, notes = [], []
        changed = at.handle_be_stop_move(
            fake, open_pos, active, True, logs.append, notes.append)
        self.assertTrue(changed)
        self.assertEqual(len(fake.modify_calls), 1)
        pos, lock, tp, key = fake.modify_calls[0]
        self.assertEqual((pos, lock), ("42", 3687.82))
        self.assertIsNone(tp)  # TP preserved from snapshot by client
        self.assertIn("be-lock-", key)
        self.assertEqual(logs[0]["action"], "be_stop_moved")
        self.assertIn("Demo stop moved", notes[0])
        self.assertEqual(open_pos["be_stop_moved_to"], 3687.82)
        # Second cycle: idempotent, no repeat modify/log.
        changed = at.handle_be_stop_move(
            fake, open_pos, active, True, logs.append, notes.append)
        self.assertFalse(changed)
        self.assertEqual(len(fake.modify_calls), 1)

    def test_trader_modify_failure_keeps_fallback(self):
        import auto_trader as at
        open_pos, active = self._armed()
        fake = self._fake_trader_client(
            {"ok": False, "error": "patch_failed_400", "status": 400,
             "ack": {}})
        logs, notes = [], []
        at.handle_be_stop_move(fake, open_pos, active, True,
                               logs.append, notes.append)
        self.assertEqual(logs[0]["action"], "be_stop_move_failed")
        self.assertIn("fallback", logs[0]["note"])
        self.assertNotIn("be_stop_moved_to", open_pos)
        self.assertEqual(len(notes), 1)
        # Retry next cycle logs again but does not re-notify.
        at.handle_be_stop_move(fake, open_pos, active, True,
                               logs.append, notes.append)
        self.assertEqual(len(logs), 2)
        self.assertEqual(len(notes), 1)
        self.assertEqual(len(fake.modify_calls), 2)

    def test_trader_verify_mismatch_is_failure(self):
        import auto_trader as at
        open_pos, active = self._armed()
        fake = self._fake_trader_client(
            {"ok": True, "old_stop": 3697.68,
             "take_profit_price": 3668.91, "already": False,
             "order_id": 1}, snap_stop="3697.680")
        logs, notes = [], []
        at.handle_be_stop_move(fake, open_pos, active, True,
                               logs.append, notes.append)
        self.assertEqual(logs[0]["action"], "be_stop_move_failed")
        self.assertEqual(logs[0]["reason"], "verify_mismatch")
        self.assertNotIn("be_stop_moved_to", open_pos)

    def test_trader_dry_run_no_write(self):
        import auto_trader as at
        open_pos, active = self._armed()
        fake = self._fake_trader_client({"ok": True})
        logs, notes = [], []
        changed = at.handle_be_stop_move(
            fake, open_pos, active, False, logs.append, notes.append)
        self.assertTrue(changed)
        self.assertEqual(fake.modify_calls, [])
        self.assertEqual(logs[0]["action"], "would_modify_stop")

    def test_trader_prime_and_unarmed_never_modify(self):
        import auto_trader as at
        fake = self._fake_trader_client({"ok": True})
        logs, notes = [], []
        open_pos, active = self._armed()
        open_pos["strategy"] = "prime"
        self.assertFalse(at.handle_be_stop_move(
            fake, open_pos, active, True, logs.append, notes.append))
        open_pos, active = self._armed()
        active["be_armed"] = False
        active["be_stop"] = None
        self.assertFalse(at.handle_be_stop_move(
            fake, open_pos, active, True, logs.append, notes.append))
        self.assertEqual(fake.modify_calls, [])
        self.assertEqual(logs, [])


class TestFillSlippage(unittest.TestCase):
    """Fill-relative SL/TP + 0.3R slippage guard (2026-12-15).
    Incident: Prime SHORT paper 3677.90/stop 3689.49/target
    3648.93 filled 3669.321 (0.74R) -> real risk $161, RR ~1.0.
    Fake clients only -- no network, no orders."""

    def _fake(self, fill="3669.321", stop="3689.490", tp="3648.930",
              modify_ok=True):
        class Fake:
            def __init__(self):
                self.modify_calls = []
                self.close_calls = []
                self.snap = {
                    "positions": [{"position_id": "27794269",
                                   "open_price": fill}],
                    "orders": [{"order_type": "sltp", "order_id": 9,
                                "position_id": "27794269",
                                "stop_loss_price": stop,
                                "take_profit_price": tp}]}
            def get_snapshot(self):
                return 200, self.snap
            def modify_sltp(self, position_id, new_stop, new_tp,
                            idempotency_key=None):
                self.modify_calls.append(
                    (position_id, new_stop, new_tp, idempotency_key))
                if not modify_ok:
                    return {"ok": False, "error": "patch_failed_400",
                            "status": 400, "ack": {}}
                self.snap["orders"][0]["stop_loss_price"] = f"{new_stop:.3f}"
                self.snap["orders"][0]["take_profit_price"] = f"{new_tp:.3f}"
                return {"ok": True, "already": False, "order_id": 9}
            def close_position(self, position_id, idempotency_key=None):
                self.close_calls.append((position_id, idempotency_key))
                return 202, {"ok": 1}
        return Fake()

    def _incident(self):
        # Trader state exactly as the pre-fix code wrote it.
        open_pos = {"position_id": "27794269",
                    "entry_time": "2026-12-14 23:00:00+07:00",
                    "side": "SHORT", "strategy": "prime",
                    "close_key": "close-prime-x-sell"}
        active = {"dir": -1, "entry": 3677.9, "stop": 3689.49,
                  "target": 3648.93,
                  "entry_time": open_pos["entry_time"]}
        return open_pos, active

    def test_client_modify_sltp_both_fields_and_already(self):
        import exness_client as ec
        c = ec.ExnessClient(creds={
            "api_key": "test", "private_key": "00" * 64,
            "account_id": "30000281018",
            "gateway": "https://api.exness.com"})
        snap = {"positions": [{"position_id": 27794269}],
                "orders": [{"order_type": "sltp", "order_id": 9,
                            "position_id": 27794269,
                            "stop_loss_price": "3689.490",
                            "take_profit_price": "3648.930"}]}
        c.get_snapshot = lambda: (200, snap)
        calls = []
        c._request_ap = lambda method, path, body=None, \
            idempotency_key="": (calls.append(
                (method, path, body, idempotency_key)) or (202, {"ok": 1}))
        res = c.modify_sltp(27794269, 3680.911, 3640.351,
                            idempotency_key="fill-adjust-test")
        self.assertTrue(res["ok"])
        self.assertEqual(calls[0][2], {"stop_loss_price": "3680.911",
                                       "take_profit_price": "3640.351"})
        # Both already at target: no PATCH. Stop-only match still PATCHes.
        snap["orders"][0].update(stop_loss_price="3680.911",
                                 take_profit_price="3640.351")
        res = c.modify_sltp(27794269, 3680.911, 3640.351)
        self.assertTrue(res["already"])
        self.assertEqual(len(calls), 1)
        res = c.modify_sltp(27794269, 3680.911, 3639.0)
        self.assertFalse(res["already"])
        self.assertEqual(len(calls), 2)

    def test_reconciliation_fixes_incident_position_once(self):
        import auto_trader as at
        open_pos, active = self._incident()
        fake = self._fake()
        logs, notes = [], []
        changed = at.handle_fill_reconciliation(
            fake, open_pos, active, True, logs.append, notes.append)
        self.assertTrue(changed)
        # 0.74R slippage but existing position is adjusted, NOT closed.
        self.assertEqual(fake.close_calls, [])
        self.assertEqual(len(fake.modify_calls), 1)
        _, new_stop, new_tp, key = fake.modify_calls[0]
        self.assertAlmostEqual(new_stop, 3680.911)   # fill + 11.59
        self.assertAlmostEqual(new_tp, 3640.351)     # fill - 28.97
        self.assertIn("fill-adjust-prime-", key)
        self.assertEqual(logs[0]["action"], "fill_adjusted")
        self.assertAlmostEqual(logs[0]["slippage"], -8.579, places=3)
        self.assertAlmostEqual(open_pos["fill_price"], 3669.321)
        self.assertTrue(open_pos["fill_adjusted"])
        self.assertIn("re-anchored", notes[0])
        # Idempotent across cycles/restarts (flag persisted in state).
        changed = at.handle_fill_reconciliation(
            fake, open_pos, active, True, logs.append, notes.append)
        self.assertFalse(changed)
        self.assertEqual(len(fake.modify_calls), 1)
        self.assertEqual(len(logs), 1)

    def test_fill_equals_paper_no_adjust(self):
        import auto_trader as at
        open_pos, active = self._incident()
        fake = self._fake(fill="3677.900")
        logs, notes = [], []
        changed = at.handle_fill_reconciliation(
            fake, open_pos, active, True, logs.append, notes.append)
        self.assertTrue(changed)  # flag + fill recorded
        self.assertEqual(fake.modify_calls, [])
        self.assertEqual(logs, [])
        self.assertEqual(notes, [])
        self.assertTrue(open_pos["fill_adjusted"])
        self.assertEqual(open_pos["slippage"], 0.0)

    def test_long_small_slippage_adjusts_both(self):
        import auto_trader as at
        open_pos = {"position_id": "27794269", "strategy": "asia",
                    "entry_time": "2026-12-15 10:00:00+07:00",
                    "side": "LONG"}
        active = {"dir": 1, "entry": 3600.0, "stop": 3590.0,
                  "target": 3625.0, "entry_time": open_pos["entry_time"]}
        fake = self._fake(fill="3602.000", stop="3590.000", tp="3625.000")
        logs, notes = [], []
        at.handle_fill_reconciliation(
            fake, open_pos, active, True, logs.append, notes.append)
        _, new_stop, new_tp, _ = fake.modify_calls[0]
        self.assertEqual((new_stop, new_tp), (3592.0, 3627.0))
        self.assertEqual(logs[0]["action"], "fill_adjusted")

    def test_guard_threshold_strictly_beyond_0_3r(self):
        import auto_trader as at
        self.assertFalse(at.slippage_guard_trips(3.0, 10.0))   # =0.3R
        self.assertFalse(at.slippage_guard_trips(-3.0, 10.0))
        self.assertTrue(at.slippage_guard_trips(3.01, 10.0))
        self.assertTrue(at.slippage_guard_trips(-8.579, 11.59))  # incident
        self.assertFalse(at.slippage_guard_trips(0.0, 10.0))

    def test_be_armed_lock_stop_wins_target_only(self):
        import auto_trader as at
        open_pos = {"position_id": "27794269", "strategy": "asia",
                    "entry_time": "2026-12-15 10:00:00+07:00",
                    "side": "SHORT"}
        active = {"dir": -1, "entry": 3689.46, "stop": 3697.68,
                  "target": 3668.91, "be_armed": True,
                  "be_stop": 3687.82,
                  "entry_time": open_pos["entry_time"]}
        # Lock already moved server-side; fill slipped to 3685.00.
        fake = self._fake(fill="3685.000", stop="3687.820", tp="3668.910")
        logs, notes = [], []
        at.handle_fill_reconciliation(
            fake, open_pos, active, True, logs.append, notes.append)
        _, send_stop, send_tp, _ = fake.modify_calls[0]
        self.assertEqual(send_stop, 3687.82)        # lock untouched
        self.assertAlmostEqual(send_tp, 3664.45)    # 3685 - 20.55
        self.assertTrue(logs[0]["be_armed"])

    def test_patch_failure_warns_once_flag_unset_retries(self):
        import auto_trader as at
        open_pos, active = self._incident()
        fake = self._fake(modify_ok=False)
        logs, notes = [], []
        at.handle_fill_reconciliation(
            fake, open_pos, active, True, logs.append, notes.append)
        self.assertEqual(logs[0]["action"], "fill_adjust_failed")
        self.assertNotIn("fill_adjusted", open_pos)
        self.assertEqual(len(notes), 1)
        at.handle_fill_reconciliation(
            fake, open_pos, active, True, logs.append, notes.append)
        self.assertEqual(len(logs), 2)          # retry logged
        self.assertEqual(len(notes), 1)         # warned once
        self.assertEqual(len(fake.modify_calls), 2)

    def test_dry_run_would_adjust_and_would_close_no_writes(self):
        import auto_trader as at
        open_pos, active = self._incident()
        open_pos["fill_price"] = 3675.0
        fake = self._fake()
        logs, notes = [], []
        changed = at.handle_fill_reconciliation(
            fake, open_pos, active, False, logs.append, notes.append)
        self.assertTrue(changed)
        self.assertEqual(logs[0]["action"], "would_adjust")
        self.assertEqual(fake.modify_calls, [])
        self.assertEqual(fake.close_calls, [])
        # Pending guard close in dry-run: would_close_slippage only.
        open_pos, active = self._incident()
        open_pos.update(fill_price=3669.321, slippage=-8.579,
                        slippage_r=0.7402, slippage_guard_close=True)
        logs, notes = [], []
        changed = at.handle_fill_reconciliation(
            fake, open_pos, active, False, logs.append, notes.append)
        self.assertTrue(changed)
        self.assertEqual(logs[0]["action"], "would_close_slippage")
        self.assertTrue(open_pos["slippage_closed"])
        self.assertEqual(fake.close_calls, [])


class TestChartSnapshots(unittest.TestCase):
    """Chart-img Telegram photos after setup/entry alerts
    (2026-12-14, Master B approved, phone-side). Fake HTTP only:
    chart fetch via patched build_opener, sendPhoto via patched
    urlopen, text alerts via patched send_telegram."""

    PNG = b"\x89PNG\r\n\x1a\nfake-chart-bytes"
    KEY = "fake-chart-key-123"

    def setUp(self):
        import telegram as tg
        self.tg = tg
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["DATA_DIR"] = self.tmp.name
        os.environ["CHART_IMG_API_KEY"] = self.KEY
        os.environ["TELEGRAM_BOT_TOKEN"] = "fake-bot-token"
        w.usd_bias = lambda: (0, None)
        w._chart_disabled_logged = False
        self.texts, self.fetches, self.photos = [], [], []
        self.fetch_error = None
        self._orig_send = w.send_telegram
        self._orig_opener = w.urllib.request.build_opener
        self._orig_urlopen = tg.urllib.request.urlopen
        w.send_telegram = lambda text, chat_id=None: (
            self.texts.append(text) or True)

        outer = self

        class FakeResp:
            def __init__(self, body):
                self._body = body
                self.status = 200

            def read(self):
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        class FakeOpener:
            def open(self, req, timeout=None):
                outer.fetches.append(req)
                if outer.fetch_error is not None:
                    raise outer.fetch_error
                return FakeResp(outer.PNG)

        w.urllib.request.build_opener = lambda *a, **k: FakeOpener()

        def fake_urlopen(req, timeout=None):
            outer.photos.append(req)
            return FakeResp(b'{"ok": true}')

        tg.urllib.request.urlopen = fake_urlopen

    def tearDown(self):
        w.send_telegram = self._orig_send
        w.urllib.request.build_opener = self._orig_opener
        self.tg.urllib.request.urlopen = self._orig_urlopen
        w._chart_disabled_logged = False
        for var in ("DATA_DIR", "CHART_IMG_API_KEY",
                    "TELEGRAM_BOT_TOKEN"):
            os.environ.pop(var, None)
        self.tmp.cleanup()

    def _hand(self, specs):
        return [{"time": w.parse_dt(t), "open": o, "high": h,
                 "low": l, "close": c, "upper": 3601.0,
                 "lower": 3599.0, "atr": 5.0}
                for t, o, h, l, c in specs]

    def _run(self, specs, now_at, state=None, incremental=True):
        if state is None:
            state = {"last_bar": specs[0][0], "pending": None,
                     "active": None}
        if not incremental:
            w.advance_state(self._hand(specs), state,
                            w.parse_dt(now_at), "7989720061", False)
            return state
        # Replay like the phone loop: each bar processed 45s after
        # its close (v1.1.10 timing), so alerts are fresh per bar.
        for i, spec in enumerate(specs):
            t = w.parse_dt(spec[0]) + timedelta(minutes=15, seconds=45)
            w.advance_state(self._hand(specs[:i + 1]), state, t,
                            "7989720061", False)
        return state

    def _payloads(self):
        return [json.loads(req.data.decode())
                for req in self.fetches]

    def _captions(self):
        out = []
        for req in self.photos:
            body = req.data.decode(errors="replace")
            out.append(body)
        return out

    # Breakout 18:00, retest entry 18:15, target exit 18:30,
    # forming bar 18:45 (closed bars exclude the last).
    WALK = [
        ("2026-12-14T17:45:00+07:00", 3600, 3601, 3599, 3600),
        ("2026-12-14T18:00:00+07:00", 3600, 3621, 3599, 3620),
        ("2026-12-14T18:15:00+07:00", 3620, 3621, 3600, 3600.5),
        ("2026-12-14T18:30:00+07:00", 3600.5, 3614, 3600, 3613.5),
    ]

    def test_setup_entry_exit_send_drawn_snapshots(self):
        self._run(self.WALK, "2026-12-14T18:45:45+07:00")
        # breakout/entry/exit + fresh breakout claimed on the exit
        # bar (multi-position: open trade no longer blocks claims)
        self.assertEqual(len(self.texts), 4)
        self.assertEqual(len(self.fetches), 4)
        self.assertEqual(len(self.photos), 4)
        caps = self._captions()
        self.assertIn("🟢 PRIME · 📸 BREAKOUT LONG", caps[0])
        self.assertIn("waiting $3,601.00", caps[0])
        self.assertIn("candle 18:00", caps[0])
        self.assertIn("OANDA:XAUUSD 15m", caps[0])
        self.assertIn("📸 ENTRY LONG", caps[1])
        self.assertIn("entry $3,600.50", caps[1])
        self.assertIn("candle 18:15", caps[1])
        self.assertIn("📸 EXIT LONG", caps[2])
        self.assertIn("target +2.44R", caps[2])
        # Drawings per event; NO studies/volume anywhere.
        payloads = self._payloads()
        for payload in payloads:
            self.assertNotIn("studies", payload)
            self.assertLessEqual(len(payload["drawings"]), 3)
        setup = payloads[0]["drawings"]
        self.assertEqual([d["name"] for d in setup],
                         ["Horizontal Line"] * 3)
        self.assertEqual(
            [d["input"]["price"] for d in setup],
            [3601.0, 3596.0, 3613.5])  # waiting/stop/target preview
        entry = payloads[1]["drawings"]
        self.assertEqual(len(entry), 1)
        self.assertEqual(entry[0]["name"], "Long Position")
        self.assertEqual(entry[0]["input"], {
            "startDatetime": "2026-12-14T11:00:00.000Z",
            "entryPrice": 3600.5, "targetPrice": 3613.0,
            "stopPrice": 3595.5})
        exit_d = payloads[2]["drawings"]
        self.assertEqual([d["name"] for d in exit_d],
                         ["Long Position", "Order Line"])
        self.assertEqual(exit_d[1]["input"]["price"], 3613.0)
        self.assertIn("EXIT target +2.44R",
                      exit_d[1]["input"]["text"])
        # Fetch payload/headers per chart-img API v2.
        req = self.fetches[0]
        self.assertEqual(req.full_url, w.CHART_IMG_URL)
        self.assertEqual(req.get_header("X-api-key"), self.KEY)
        payload = json.loads(req.data.decode())
        self.assertEqual(payload["symbol"], "OANDA:XAUUSD")
        self.assertEqual(payload["interval"], "15m")
        self.assertEqual(payload["timezone"], "Asia/Bangkok")
        self.assertEqual((payload["width"], payload["height"]),
                         (800, 600))
        # Photo is multipart sendPhoto carrying the PNG bytes.
        self.assertIn("/sendPhoto", self.photos[0].full_url)
        self.assertIn(self.PNG, self.photos[0].data)
        counter = json.loads(
            (Path(self.tmp.name) / "chart_snapshots.json").read_text())
        self.assertEqual(counter, {
            "date": "2026-12-14", "count": 4,
            "last_snapshot_at": "2026-12-14T18:45:45+07:00"})

    def test_progress_sends_snapshot(self):
        # Breakout, then price stays away: progress note at candle
        # 6, no entry. Only the breakout snapshot may fire.
        specs = [self.WALK[0], self.WALK[1]]
        t0 = w.parse_dt("2026-12-14T18:15:00+07:00")
        for i in range(7):
            t = t0 + timedelta(minutes=15 * i)
            specs.append((w.fmt_dt(t).replace(" ", "T"),
                          3630, 3631, 3629, 3630))
        # Two runs, like the phone loop: breakout alert fresh in
        # run 1, progress note fresh in run 2 (candle 6 at 19:30);
        # both get a drawn photo.
        state = self._run(specs[:3], "2026-12-14T18:05:00+07:00")
        self._run(specs, "2026-12-14T19:35:00+07:00", state=state)
        self.assertTrue(any("STILL WAITING" in t for t in self.texts))
        self.assertEqual(len(self.fetches), 2)
        self.assertEqual(len(self.photos), 2)
        self.assertIn("📸 PROGRESS LONG", self._captions()[1])
        prog = self._payloads()[1]["drawings"]
        self.assertEqual(len(prog), 1)
        self.assertEqual(prog[0]["input"]["price"], 3601.0)
        self.assertEqual(prog[0]["input"]["text"],
                         "WAITING candle 6 of 12")

    def test_stale_suppressed_alert_no_snapshot(self):
        # now 45 min after breakout bar: claim still allowed
        # (<=1h) but the text alert is stale-suppressed (>30m).
        specs = self.WALK[:3]
        self._run(specs, "2026-12-14T18:46:00+07:00",
                  incremental=False)
        self.assertEqual(self.texts, [])
        self.assertEqual(self.fetches, [])
        self.assertEqual(self.photos, [])

    def test_missing_key_disabled_no_http(self):
        import io
        from contextlib import redirect_stderr
        os.environ.pop("CHART_IMG_API_KEY", None)
        err = io.StringIO()
        with redirect_stderr(err):
            self._run(self.WALK, "2026-12-14T18:45:45+07:00")
        self.assertEqual(len(self.texts), 4)  # alerts unaffected
        self.assertEqual(self.fetches, [])
        self.assertEqual(self.photos, [])
        self.assertIn("chart snapshots disabled", err.getvalue())
        self.assertNotIn(self.KEY, err.getvalue())

    def test_key_from_data_dir_file(self):
        os.environ.pop("CHART_IMG_API_KEY", None)
        (Path(self.tmp.name) / ".chart_img_key").write_text(
            self.KEY + "\n")
        self._run(self.WALK[:3],
                  "2026-12-14T18:20:00+07:00")
        self.assertGreaterEqual(len(self.fetches), 1)
        self.assertEqual(self.fetches[0].get_header("X-api-key"),
                         self.KEY)

    def test_daily_cap_and_rollover(self):
        counter = Path(self.tmp.name) / "chart_snapshots.json"
        counter.write_text(json.dumps(
            {"date": "2026-12-14", "count": w.CHART_DAILY_CAP}))
        self._run(self.WALK, "2026-12-14T18:45:45+07:00")
        self.assertEqual(self.fetches, [])
        self.assertEqual(len(self.texts), 4)
        # Yesterday's counter does not block today; resets to today.
        counter.write_text(json.dumps(
            {"date": "2026-12-13", "count": w.CHART_DAILY_CAP}))
        self._run(self.WALK, "2026-12-14T18:45:45+07:00")
        self.assertEqual(len(self.fetches), 4)
        self.assertEqual(json.loads(counter.read_text()), {
            "date": "2026-12-14", "count": 4,
            "last_snapshot_at": "2026-12-14T18:45:45+07:00"})
        # Corrupt counter fails open.
        counter.write_text("{not json")
        self.assertEqual(w._chart_count_today("2026-12-14"), 0)

    def test_fetch_failure_fail_open_key_not_logged(self):
        import io
        import urllib.error
        from contextlib import redirect_stderr, redirect_stdout
        self.fetch_error = urllib.error.HTTPError(
            w.CHART_IMG_URL, 429, "rate limited", None, None)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self._run(self.WALK, "2026-12-14T18:45:45+07:00")
        self.assertEqual(len(self.texts), 4)  # alerts still sent
        self.assertEqual(self.photos, [])
        self.assertIn("chart fetch failed: HTTP 429", err.getvalue())
        self.assertNotIn(self.KEY, out.getvalue() + err.getvalue())
        # Failed fetches do not consume the counter.
        self.assertFalse(
            (Path(self.tmp.name) / "chart_snapshots.json").exists())

    def test_chart_health_env_key_today_counter(self):
        counter = Path(self.tmp.name) / "chart_snapshots.json"
        counter.write_text(json.dumps({
            "date": "2026-12-14", "count": 3,
            "last_snapshot_at": "2026-12-14T18:15:00+07:00"}))
        now = w.parse_dt("2026-12-14T21:00:00+07:00")
        health = w.chart_health(now)
        self.assertEqual(health, {
            "chart_key_present": True,
            "chart_snapshots_today": 3,
            "chart_snapshots_cap": 20,
            "chart_last_snapshot_at": "2026-12-14T18:15:00+07:00"})
        self.assertNotIn(self.KEY, json.dumps(health))
        # Daemon /health payload carries the fields, key absent,
        # even with no demo_state.json present (fail-open path).
        saved = dict(daemon.STATUS)
        try:
            daemon.read_state_for_health()
            payload = json.dumps(daemon.STATUS)
            self.assertTrue(daemon.STATUS["chart_key_present"])
            self.assertEqual(daemon.STATUS["chart_snapshots_cap"], 20)
            self.assertNotIn(self.KEY, payload)
            # Existing watchdog fields untouched.
            for field in ("status", "last_run", "last_bar",
                          "pending", "active", "strategies",
                          "state_version", "mode", "version",
                          "error", "runs"):
                self.assertIn(field, daemon.STATUS)
        finally:
            daemon.STATUS.clear()
            daemon.STATUS.update(saved)

    def test_chart_health_file_key_and_stale_counter(self):
        os.environ.pop("CHART_IMG_API_KEY", None)
        now = w.parse_dt("2026-12-14T21:00:00+07:00")
        # Absent key + no counter: all defaults.
        self.assertEqual(w.chart_health(now), {
            "chart_key_present": False,
            "chart_snapshots_today": 0,
            "chart_snapshots_cap": 20,
            "chart_last_snapshot_at": None})
        # Key file present; yesterday's counter: today resets to
        # 0 but the last-snapshot time still surfaces.
        (Path(self.tmp.name) / ".chart_img_key").write_text(
            self.KEY + "\n")
        (Path(self.tmp.name) / "chart_snapshots.json").write_text(
            json.dumps({
                "date": "2026-12-13", "count": w.CHART_DAILY_CAP,
                "last_snapshot_at": "2026-12-13T19:00:00+07:00"}))
        health = w.chart_health(now)
        self.assertTrue(health["chart_key_present"])
        self.assertEqual(health["chart_snapshots_today"], 0)
        self.assertEqual(health["chart_last_snapshot_at"],
                         "2026-12-13T19:00:00+07:00")
        self.assertNotIn(self.KEY, json.dumps(health))
        # Whitespace-only key file counts as absent.
        (Path(self.tmp.name) / ".chart_img_key").write_text(" \n")
        self.assertFalse(w.chart_health(now)["chart_key_present"])

    def test_chart_health_corrupt_counter_fail_open(self):
        import io
        from contextlib import redirect_stderr, redirect_stdout
        counter = Path(self.tmp.name) / "chart_snapshots.json"
        now = w.parse_dt("2026-12-14T21:00:00+07:00")
        for bad in ("{not json", "[1, 2]",
                    json.dumps({"date": "2026-12-14",
                                "count": "many",
                                "last_snapshot_at": 123})):
            counter.write_text(bad)
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                health = w.chart_health(now)
            self.assertTrue(health["chart_key_present"])  # env key
            self.assertEqual(health["chart_snapshots_today"], 0)
            self.assertEqual(health["chart_snapshots_cap"], 20)
            self.assertIsNone(health["chart_last_snapshot_at"])
            self.assertNotIn(self.KEY,
                             out.getvalue() + err.getvalue()
                             + json.dumps(health))
        # Backward compatible: pre-v1.1.6 {date, count} counter.
        counter.write_text(json.dumps(
            {"date": "2026-12-14", "count": 5}))
        health = w.chart_health(now)
        self.assertEqual(health["chart_snapshots_today"], 5)
        self.assertIsNone(health["chart_last_snapshot_at"])

    def test_last_snapshot_at_persisted_and_surfaced(self):
        self._run(self.WALK, "2026-12-14T18:45:45+07:00")
        health = w.chart_health(
            w.parse_dt("2026-12-14T21:00:00+07:00"))
        self.assertEqual(health["chart_snapshots_today"], 4)
        self.assertEqual(health["chart_last_snapshot_at"],
                         "2026-12-14T18:45:45+07:00")

    def test_drawing_builders_all_events(self):
        # Setup previews are direction-aware.
        short = w.setup_drawings(-1, 3692.32, 8.22)
        self.assertEqual([d["input"]["price"] for d in short],
                         [3692.32, 3700.54, 3671.77])
        self.assertIn("SHORT", short[0]["input"]["text"])
        self.assertEqual(short[0]["override"]["lineWidth"], 3)
        self.assertEqual(short[1]["override"]["lineStyle"], 1)
        long = w.setup_drawings(1, 3601.0, 5.0)
        self.assertEqual([d["input"]["price"] for d in long],
                         [3601.0, 3596.0, 3613.5])
        # Entry position, start = breakout candle in UTC.
        trade = {"dir": -1, "entry": 3689.46, "stop": 3697.68,
                 "target": 3668.91, "lots": 0.12,
                 "entry_time": "2026-12-14 15:30:00+07:00",
                 "signal_time": "2026-12-14 15:15:00+07:00"}
        entry = w.entry_drawings(trade)
        self.assertEqual(entry[0]["name"], "Short Position")
        self.assertEqual(entry[0]["input"]["startDatetime"],
                         "2026-12-14T08:15:00.000Z")
        # No signal_time: start falls back to entry - 2h.
        bare = {k: v for k, v in trade.items()
                if k != "signal_time"}
        self.assertEqual(
            w.entry_drawings(bare)[0]["input"]["startDatetime"],
            "2026-12-14T06:30:00.000Z")
        # BE lock: original box + orange order line; lock is NOT
        # the position stopPrice.
        be = w.be_drawings(trade, 3687.82, 0.12)
        self.assertEqual([d["name"] for d in be],
                         ["Short Position", "Order Line"])
        self.assertEqual(be[0]["input"]["stopPrice"], 3697.68)
        self.assertEqual(be[1]["input"], {
            "text": "LOCK stop +0.2R", "quantity": "0.12 lots",
            "price": 3687.82})
        self.assertEqual(
            be[1]["override"]["quantityBackgroundColor"],
            "rgba(255,183,77,1)")
        # Exit colours by R sign; original stop kept for lock exit.
        win = w.exit_drawings(trade, "breakeven_lock", 3687.82,
                              0.16, 0.12)
        self.assertEqual(win[0]["input"]["stopPrice"], 3697.68)
        self.assertEqual(win[1]["override"]["lineColor"],
                         "rgb(8,153,129)")
        loss = w.exit_drawings(trade, "stop", 3697.68, -1.04, 0.12)
        self.assertEqual(loss[1]["override"]["lineColor"],
                         "rgb(242,54,69)")
        self.assertIn("EXIT stop -1.04R",
                      loss[1]["input"]["text"])
        # Invalid levels fall back to plain (no drawings).
        bad = dict(trade, stop=3600.0)  # short stop below entry
        self.assertEqual(w.entry_drawings(bad), [])
        self.assertEqual(w.chart_payload(w.entry_drawings(bad)),
                         w.chart_payload())
        # Payload: never studies/volume, drawings capped at 3.
        payload = w.chart_payload(short + long)
        self.assertNotIn("studies", payload)
        self.assertNotIn("Volume", json.dumps(payload))
        self.assertEqual(len(payload["drawings"]), 3)

    def test_blocked_sends_no_snapshot(self):
        w.usd_bias = lambda: (-1, None)  # shorts only; LONG blocked
        self._run(self.WALK[:3],
                  "2026-12-14T18:20:00+07:00")
        self.assertTrue(any("blocked" in t for t in self.texts))
        self.assertEqual(len(self.fetches), 1)  # breakout only
        self.assertEqual(len(self.photos), 1)

    def test_be_armed_sends_lock_snapshot(self):
        state = {"last_bar": "2026-12-15 10:45:00+07:00",
                 "strategies": {
                     "prime": {"pending": None, "active": None},
                     "asia": {"pending": None, "active": {
                         "dir": -1, "strategy": "asia",
                         "entry": 3689.46, "stop": 3697.68,
                         "target": 3668.91, "stop_dist": 8.22,
                         "entry_time": "2026-12-15 10:30:00+07:00",
                         "signal_time": "2026-12-15 10:15:00+07:00",
                         "lots": 0.12, "bars_held": 1,
                         "be_armed": False, "be_stop": None,
                         "ctx": None}}},
                 "shadow": []}

        specs = [
            ("2026-12-15T10:45:00+07:00", 3680, 3685, 3675, 3680),
            # Low reaches +2R trigger 3673.02, high below stop.
            ("2026-12-15T11:00:00+07:00", 3680, 3686, 3672, 3675),
            ("2026-12-15T11:15:00+07:00", 3675, 3680, 3670, 3678),
        ]
        self._run(specs, "2026-12-15T11:05:00+07:00", state=state)
        self.assertTrue(any("Breakeven+lock armed" in t
                            for t in self.texts))
        # Lock photo + a fresh Asia breakout claimed while the
        # trade is open (multi-position).
        self.assertEqual(len(self.photos), 2)
        self.assertIn("🟡 ASIA · 📸 LOCK SHORT",
                      self._captions()[0])
        drawings = self._payloads()[0]["drawings"]
        self.assertEqual([d["name"] for d in drawings],
                         ["Short Position", "Order Line"])
        self.assertEqual(drawings[1]["input"]["price"], 3687.82)

    def _trade_events(self, day, n, tag="prime", start_h=18):
        events = []
        for i in range(n):
            entry_t = f"{day} {start_h + i:02d}:15:00+07:00"
            events.append({
                "type": "setup", "strategy": tag,
                "time": f"{day} {start_h + i:02d}:00:00+07:00",
                "side": "LONG", "level": 3601.0 + i, "atr": 5.0})
            events.append({
                "type": "entry", "strategy": tag, "time": entry_t,
                "side": "LONG", "entry": 3600.5 + i,
                "stop": 3595.5 + i, "target": 3613.0 + i,
                "lots": 0.2, "level": 3601.0 + i})
            events.append({
                "type": "exit", "strategy": tag,
                "time": f"{day} {start_h + i:02d}:45:00+07:00",
                "side": "LONG", "outcome": "target",
                "exit_price": 3613.0 + i, "net_R": 1.0,
                "pnl_usd": 100, "entry": 3600.5 + i,
                "entry_time": entry_t, "stop": 3595.5 + i,
                "target": 3613.0 + i, "lots": 0.2})
        return events

    def test_recap_chart_all_trades_chunked_and_photo_failure(self):
        from datetime import date
        (Path(self.tmp.name) / "demo_state.json").write_text(
            json.dumps({"last_bar": "2026-12-08 00:15:00+07:00",
                        "pending": None, "active": None}))
        events = self._trade_events("2026-12-07", 4)
        (Path(self.tmp.name)
         / "demo_paper_trades.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in events))
        charts = daemon.session_recap_charts(
            "prime", date(2026, 12, 7))
        # All 4 trades drawn, chunked 3+1, none dropped.
        self.assertEqual(len(charts), 2)
        self.assertEqual([len(d) for _, d in charts], [3, 1])
        caption = charts[0][0]
        self.assertIn("🟢 PRIME · 📸 RECAP Mon Dec 7", caption)
        self.assertIn("🟢 PRIME 4 trades +4.00R", caption)
        self.assertIn("part 1/2", caption)
        self.assertIn("part 2/2", charts[1][0])
        self.assertEqual(charts[0][1][0]["input"]["entryPrice"],
                         3600.5)
        self.assertEqual(charts[1][1][0]["input"]["entryPrice"],
                         3603.5)
        # Photo failure (even raising) never blocks recap marking.
        sent, photos = [], []

        def boom(caption, drawings, chat_id, dry_run, now):
            photos.append((caption, drawings))
            raise RuntimeError("photo down")

        text = daemon.maybe_alive_notes(
            datetime(2026, 12, 8, 0, 30, tzinfo=w.PP),
            dry_run=False,
            send_fn=lambda t, chat_id=None, dry_run=False: (
                sent.append(t) or True),
            photo_fn=boom)
        self.assertIn("Session recap", text)
        self.assertEqual(len(photos), 1)  # first chunk raises
        notes = json.loads((Path(self.tmp.name)
                            / "alive_notes.json").read_text())
        self.assertEqual(notes["prime"]["recap_date"], "2026-12-07")
        # Quiet session: plain chart, quiet caption.
        (Path(self.tmp.name)
         / "demo_paper_trades.jsonl").write_text("")
        caption, drawings = daemon.session_recap_chart(
            "asia", date(2026, 12, 7))
        self.assertIn("quiet day", caption)
        self.assertEqual(drawings, [])

    def test_digest_chart_all_trades_chunked_and_quiet(self):
        events = (self._trade_events("2026-12-14", 2, tag="asia",
                                     start_h=9)
                  + self._trade_events("2026-12-14", 2, tag="prime",
                                       start_h=18))
        (Path(self.tmp.name)
         / "demo_paper_trades.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in events))
        now = w.parse_dt("2026-12-15T08:00:00+07:00")
        charts = w.demo_digest_charts(w.empty_state(), now=now)
        self.assertEqual(len(charts), 2)
        self.assertEqual([len(d) for _, d in charts], [3, 1])
        caption = charts[0][0]
        self.assertIn("📸 DIGEST Mon Dec 14", caption)
        self.assertIn("🟢 PRIME 2 trades +2.00R", caption)
        self.assertIn("🟡 ASIA 2 trades +2.00R", caption)
        self.assertIn("combined net +4.00R", caption)
        self.assertIn("part 1/2", caption)
        # Chronological: last drawn is the final Prime trade.
        self.assertEqual(charts[1][1][-1]["input"]["entryPrice"],
                         3601.5)
        (Path(self.tmp.name)
         / "demo_paper_trades.jsonl").write_text("")
        caption, drawings = w.demo_digest_chart(w.empty_state(),
                                                now=now)
        self.assertIn("quiet day", caption)
        self.assertEqual(drawings, [])

    def test_digest_sends_photo_after_text(self):
        orig_text, orig_chart = w.demo_digest_text, w.demo_digest_charts
        w.demo_digest_text = lambda state: "digest text"
        w.demo_digest_charts = lambda state, now=None: [
            ("📋 📸 DIGEST test · OANDA:XAUUSD 15m",
             w.progress_drawings(3601.0))]
        try:
            rc = w.main(["--chat-id", "7989720061", "--digest"])
        finally:
            w.demo_digest_text, w.demo_digest_charts = (
                orig_text, orig_chart)
        self.assertEqual(rc, 0)
        self.assertEqual(self.texts, ["digest text"])
        self.assertEqual(len(self.photos), 1)
        self.assertIn("📸 DIGEST test", self._captions()[0])
        self.assertNotIn("studies", self._payloads()[0])

    def test_sync_never_includes_chart_key(self):
        (Path(self.tmp.name) / ".chart_img_key").write_text(self.KEY)
        (Path(self.tmp.name) / "demo_state.json").write_text(
            json.dumps({"last_bar": None}))
        snap = build_snapshot(Path(self.tmp.name))
        self.assertNotIn(self.KEY, json.dumps(snap))
        self.assertNotIn(".chart_img_key", snap["files"])


class TestWsEvents(unittest.TestCase):
    """Server Events WS instant TP/SL alerts (2026-12-15).
    Mock frames/events only, no network."""

    def setUp(self):
        import ws_events as ws
        self.ws = ws
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["DATA_DIR"] = self.tmp.name
        self.texts, self.photos = [], []
        self.now = w.parse_dt("2026-12-15T19:00:05+07:00")
        # Paper active Prime SHORT + tracked demo position.
        state = w.empty_state()
        state["strategies"]["prime"]["active"] = {
            "dir": -1, "strategy": "prime", "entry": 3677.9,
            "stop": 3689.49, "target": 3648.93, "stop_dist": 11.59,
            "entry_time": "2026-12-14 23:00:00+07:00",
            "signal_time": "2026-12-14 22:45:00+07:00",
            "lots": 0.08, "bars_held": 3}
        (Path(self.tmp.name) / "demo_state.json").write_text(
            json.dumps(state))
        self.tstate = {"open_position": {
            "position_id": "27794269", "strategy": "prime",
            "entry_time": "2026-12-14 23:00:00+07:00",
            "side": "SHORT", "dir": -1, "paper_entry": 3677.9,
            "planned_stop": 3689.49, "planned_target": 3648.93,
            "lots": 0.08, "fill_price": 3669.321}}
        (Path(self.tmp.name)
         / "trader_state_demo.json").write_text(
            json.dumps(self.tstate))

    def tearDown(self):
        os.environ.pop("DATA_DIR", None)
        self.tmp.cleanup()

    def _handle(self, payload):
        return self.ws.handle_close_event(
            payload, "7989720061", now=self.now,
            send_fn=lambda t: self.texts.append(t) or True,
            photo_fn=lambda c, d, chat, dry, now: (
                self.photos.append((c, d)) or True))

    def test_frame_codec_masked_and_fragmented(self):
        frame = self.ws.encode_frame("hello", mask_key=b"\x01\x02\x03\x04")
        dec = self.ws.FrameDecoder()
        self.assertEqual(dec.feed(frame[:3]), [])
        self.assertEqual(dec.feed(frame[3:]), [(1, b"hello")])
        # Server-style unmasked fragmented text + ping.
        frag = bytes([0x01, 3]) + b"abc" + bytes([0x80, 2]) + b"de"
        ping = bytes([0x89, 2]) + b"hi"
        out = self.ws.FrameDecoder().feed(frag + ping)
        self.assertEqual(out, [(1, b"abcde"), (9, b"hi")])

    def test_tp_close_alerts_once_with_photo_and_marker(self):
        payload = {"event_type": "transaction_event",
                   "status": "success",
                   "payload": {"deal": {
                       "position_id": "27794269", "entry": "out",
                       "price": "3640.351",
                       "profit": {"amount": "231.76"}},
                       "position": {"position_id": "27794269",
                                    "state": "closed",
                                    "volume": "0"}}}
        self.assertTrue(self._handle(payload))
        self.assertEqual(len(self.texts), 1)
        self.assertIn("🟢 PRIME", self.texts[0])
        self.assertIn("target hit (TP)", self.texts[0])
        self.assertIn("3,640.35", self.texts[0])
        self.assertEqual(len(self.photos), 1)
        self.assertIn("EXIT SHORT", self.photos[0][0])
        # Dedupe: same event again sends nothing; watcher sees it.
        self.assertFalse(self._handle(payload))
        self.assertEqual(len(self.texts), 1)
        self.assertTrue(w.demo_exit_notified(
            "2026-12-14 23:00:00+07:00", "prime"))
        self.assertFalse(w.demo_exit_notified(
            "2026-12-14 23:00:00+07:00", "asia"))

    def test_sl_close_outcome_and_unrelated_ignored(self):
        unrelated = {"event_type": "transaction_event",
                     "payload": {"deal": {
                         "position_id": "999", "entry": "out",
                         "price": "3600"}}}
        self.assertFalse(self._handle(unrelated))
        opening = {"event_type": "transaction_event",
                   "payload": {"deal": {
                       "position_id": "27794269", "entry": "in",
                       "price": "3669.321"}}}
        self.assertFalse(self._handle(opening))
        self.assertEqual(self.texts, [])
        sl = {"event_type": "transaction_event",
              "payload": {"position": {
                  "position_id": 27794269, "state": "closed",
                  "close_price": "3680.911"}}}
        self.assertTrue(self._handle(sl))
        self.assertIn("stop hit (SL)", self.texts[0])

    def test_snapshot_absent_alerts_present_does_not(self):
        present = {"event_type": "trading_state_snapshot",
                   "payload": {"positions": [
                       {"position_id": "27794269"}]}}
        self.assertFalse(self._handle(present))
        absent = {"event_type": "trading_state_snapshot",
                  "payload": {"positions": []}}
        self.assertTrue(self._handle(absent))
        self.assertIn("position closed", self.texts[0])

    def test_listener_reconnect_and_health_status(self):
        import threading as th
        status = {"ws_connected": False, "ws_last_event_at": None}
        stop = th.Event()
        calls = []

        class FakeConn:
            def __init__(self, msgs):
                self.msgs = list(msgs)

            def recv_message(self, timeout=30):
                if self.msgs:
                    return self.msgs.pop(0)
                raise ConnectionError("dropped")

            def close(self):
                pass

        def connect():
            calls.append(1)
            if len(calls) == 1:
                return FakeConn([json.dumps(
                    {"event_type": "transaction_event",
                     "payload": {}})])
            stop.set()
            raise ConnectionError("still down")

        listener = self.ws.EventsListener(
            "7989720061", status=status, connect_fn=connect,
            stop_event=stop)
        # Fast backoff for the test.
        orig_wait = stop.wait
        stop.wait = lambda timeout=None: orig_wait(0.01) or stop.is_set()
        listener.run()
        self.assertGreaterEqual(len(calls), 2)  # reconnected
        self.assertFalse(status["ws_connected"])
        self.assertIsNotNone(status["ws_last_event_at"])

    def test_recap_includes_both_strategies(self):
        from datetime import date
        events = []
        for tag, hour in (("asia", 10), ("prime", 19)):
            entry_t = f"2026-12-14 {hour:02d}:15:00+07:00"
            events.append({"type": "entry", "strategy": tag,
                           "time": entry_t, "side": "LONG",
                           "entry": 3600.5, "stop": 3595.5,
                           "target": 3613.0, "lots": 0.2})
            events.append({"type": "exit", "strategy": tag,
                           "time": f"2026-12-14 {hour:02d}:45:00+07:00",
                           "side": "LONG", "outcome": "target",
                           "exit_price": 3613.0, "net_R": 1.0,
                           "pnl_usd": 100, "entry": 3600.5,
                           "entry_time": entry_t, "stop": 3595.5,
                           "target": 3613.0, "lots": 0.2})
        (Path(self.tmp.name)
         / "demo_paper_trades.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in events))
        (Path(self.tmp.name) / "demo_state.json").write_text(
            json.dumps(w.empty_state()))
        # Prime recap chart must include the Asia trade too.
        charts = daemon.session_recap_charts(
            "prime", date(2026, 12, 14))
        self.assertEqual(len(charts), 1)
        self.assertEqual(len(charts[0][1]), 2)
        self.assertIn("🟡 ASIA 1 trades +1.00R", charts[0][0])
        self.assertIn("🟢 PRIME 1 trades +1.00R", charts[0][0])




class TestLoopTiming(unittest.TestCase):
    """+15min execution-delay fix (2026-12-15): wake boundary+45s and
    timestamp-based closed bars, so the just-closed M15 bar processes
    seconds after close, never a cycle late, never early."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["DATA_DIR"] = self.tmp.name
        self._orig_bias = w.usd_bias
        w.usd_bias = lambda: (0, None)

    def tearDown(self):
        w.usd_bias = self._orig_bias
        self.tmp.cleanup()
        os.environ.pop("DATA_DIR", None)

    def test_next_wake_is_boundary_plus_offset(self):
        f = daemon.next_wake_time
        self.assertEqual(f(w.parse_dt("2026-12-14T23:00:10+07:00")),
                         w.parse_dt("2026-12-14T23:00:45+07:00"))
        self.assertEqual(f(w.parse_dt("2026-12-14T23:00:45+07:00")),
                         w.parse_dt("2026-12-14T23:15:45+07:00"))
        self.assertEqual(f(w.parse_dt("2026-12-14T23:14:59+07:00")),
                         w.parse_dt("2026-12-14T23:15:45+07:00"))
        self.assertEqual(daemon.LOOP_OFFSET_SECONDS, 45)

    def test_offset_wake_still_inside_digest_and_recap_windows(self):
        wake = daemon.next_wake_time(
            w.parse_dt("2026-12-15T07:59:50+07:00"))  # Tue
        self.assertEqual(wake, w.parse_dt("2026-12-15T08:00:45+07:00"))
        daemon.STATUS["digest_date"] = None
        self.assertTrue(daemon.digest_due(wake))
        for t in ("2026-12-15T00:15:45+07:00",
                  "2026-12-15T16:15:45+07:00"):
            mins = w.parse_dt(t).hour * 60 + w.parse_dt(t).minute
            self.assertIn(mins, (15, 16 * 60 + 15))

    def _timed_bars(self):
        t0 = w.parse_dt("2026-12-14T22:45:00+07:00")
        return [{"time": t0 + timedelta(minutes=15 * i),
                 "open": 3600.0, "high": 3601.0, "low": 3599.0,
                 "close": 3600.0} for i in range(3)]  # 22:45,23:00,23:15

    def test_closed_bars_by_timestamp(self):
        bars = self._timed_bars()
        # 45s after the 23:15 boundary: 23:00 bar closed, 23:15 forming.
        got = w.closed_bars(bars, w.parse_dt("2026-12-14T23:15:45+07:00"))
        self.assertEqual([b["time"] for b in got],
                         [bars[0]["time"], bars[1]["time"]])
        # Before the boundary the 23:00 bar is still forming: excluded.
        got = w.closed_bars(bars, w.parse_dt("2026-12-14T23:14:59+07:00"))
        self.assertEqual([b["time"] for b in got], [bars[0]["time"]])
        # Exactly at close time it counts as closed.
        got = w.closed_bars(bars, w.parse_dt("2026-12-14T23:15:00+07:00"))
        self.assertEqual(len(got), 2)

    def test_just_closed_bar_processed_once_at_offset_wake(self):
        # 45 flat bars from 12:00; last bar 23:00 closes 23:15.
        t0 = w.parse_dt("2026-12-14T12:00:00+07:00")
        bars = [{"time": t0 + timedelta(minutes=15 * i),
                 "open": 3600.0, "high": 3601.0, "low": 3599.0,
                 "close": 3600.0} for i in range(45)]
        ind = w.compute_indicators(bars)
        self.assertEqual(ind[-1]["time"],
                         w.parse_dt("2026-12-14T23:00:00+07:00"))
        state = {"last_bar": w.fmt_dt(ind[-2]["time"]),
                 "pending": None, "active": None}
        now = w.parse_dt("2026-12-14T23:15:45+07:00")  # boundary+45s
        _s, processed = w.advance_state(ind, state, now,
                                        "7989720061", True)
        self.assertEqual(processed, 1)  # just-closed bar, same cycle
        self.assertEqual(state["last_bar"], w.fmt_dt(ind[-1]["time"]))
        # Next cycle: no duplicate processing.
        _s, processed = w.advance_state(ind, state, now,
                                        "7989720061", True)
        self.assertEqual(processed, 0)


class TestPaperOnlyExitLabelling(unittest.TestCase):
    """Paper-only exit labelling (2026-12-16, v1.1.11): guard
    closed demo 20:30:56 (1.63R slippage), paper stop alert 21:45
    unlabelled read as a late Exness stop. Now PAPER ONLY + demo
    close time/reason; normal and WS-notified exits unchanged."""

    ENTRY_TIME = "2026-12-16 20:15:00+07:00"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["DATA_DIR"] = self.tmp.name
        os.environ.pop("CHART_IMG_API_KEY", None)
        w.usd_bias = lambda: (0, None)
        self.texts = []
        self._orig_send = w.send_telegram
        w.send_telegram = lambda text, chat_id=None: (
            self.texts.append(text) or True)

    def tearDown(self):
        w.send_telegram = self._orig_send
        os.environ.pop("DATA_DIR", None)
        self.tmp.cleanup()

    def _write_tstate(self, tstate):
        (Path(self.tmp.name)
         / "trader_state_demo.json").write_text(json.dumps(tstate))

    def _exit_stop(self):
        # Prime SHORT paper 3640.62/stop 3648.73 (the incident);
        # 21:30 bar high reaches the stop.
        slot = {"pending": None, "active": {
            "dir": -1, "strategy": "prime", "entry": 3640.62,
            "stop": 3648.73, "target": 3620.35, "stop_dist": 8.11,
            "entry_time": self.ENTRY_TIME,
            "signal_time": "2026-12-16 20:00:00+07:00",
            "lots": 0.12, "bars_held": 4}}
        row = {"time": w.parse_dt("2026-12-16T21:30:00+07:00"),
               "open": 3645.0, "high": 3649.0, "low": 3644.0,
               "close": 3648.0}
        now = w.parse_dt("2026-12-16T21:45:45+07:00")
        w._check_exit("prime", w.STRATEGIES["prime"], slot, row,
                      "7989720061", False, now)
        self.assertEqual(slot["active"], [])
        logp = Path(self.tmp.name) / "demo_paper_trades.jsonl"
        return [json.loads(l)
                for l in logp.read_text().splitlines()]

    def test_slippage_closed_paper_exit_labelled(self):
        self._write_tstate({"open_position": None,
                            "demo_closed_early": {
                                "entry_time": self.ENTRY_TIME,
                                "strategy": "prime",
                                "at": "2026-12-16T20:30:56+07:00",
                                "reason": "slippage_guard",
                                "slippage_r": 1.6317}})
        events = self._exit_stop()
        self.assertEqual(len(self.texts), 1)
        text = self.texts[0]
        self.assertIn("EXIT — SHORT closed (PAPER ONLY)", text)
        self.assertIn("Paper only — demo position already closed "
                      "20:30:56", text)
        self.assertIn("slippage guard", text)
        self.assertIn("1.6317R", text)
        self.assertIn("not a new Exness close", text)
        self.assertNotIn("(DEMO)", text)
        ex = events[-1]
        self.assertTrue(ex["paper_only"])
        self.assertEqual(ex["demo_closed_early"]["reason"],
                         "slippage_guard")
        self.assertEqual(ex["demo_closed_early"]["at"],
                         "2026-12-16T20:30:56+07:00")

    def test_normal_exit_unchanged(self):
        self._write_tstate({"open_position": None})
        events = self._exit_stop()
        self.assertEqual(len(self.texts), 1)
        self.assertIn("EXIT — SHORT closed (DEMO)", self.texts[0])
        self.assertNotIn("PAPER ONLY", self.texts[0])
        self.assertNotIn("paper_only", events[-1])

    def test_ws_notified_no_duplicate_log_marked(self):
        self._write_tstate({"open_position": None,
                            "demo_exit_notified": {
                                "entry_time": self.ENTRY_TIME,
                                "strategy": "prime",
                                "outcome": "stop",
                                "at": "2026-12-16T21:32:10+07:00",
                                "via": "transaction_event"}})
        events = self._exit_stop()
        self.assertEqual(self.texts, [])  # instant alert covered it
        ex = events[-1]
        self.assertEqual(ex["demo_exit_notified"]["outcome"], "stop")
        self.assertNotIn("paper_only", ex)

    def test_trader_guard_retry_sets_marker(self):
        import auto_trader as at
        open_pos = {"position_id": "28453148", "strategy": "prime",
                    "entry_time": self.ENTRY_TIME, "side": "SHORT",
                    "fill_price": 3627.387, "slippage": -13.233,
                    "slippage_r": 1.6317,
                    "slippage_guard_close": True}
        active = {"dir": -1, "entry": 3640.62, "stop": 3648.73,
                  "target": 3620.35, "entry_time": self.ENTRY_TIME}

        class Fake:
            def close_position(self, pid, idempotency_key=None):
                return 202, {"ok": 1}

        logs, notes = [], []
        changed = at.handle_fill_reconciliation(
            Fake(), open_pos, active, True, logs.append,
            notes.append)
        self.assertTrue(changed)
        self.assertTrue(open_pos["slippage_closed"])
        mark = open_pos["demo_closed_early"]
        self.assertEqual(mark["reason"], "slippage_guard")
        self.assertEqual(mark["entry_time"], self.ENTRY_TIME)
        self.assertEqual(mark["slippage_r"], 1.6317)
        self.assertIn("PAPER ONLY", notes[0])

    def test_recap_line_labels_paper_only(self):
        from datetime import date
        events = [
            {"type": "entry", "strategy": "prime",
             "time": self.ENTRY_TIME, "side": "SHORT",
             "entry": 3640.62, "stop": 3648.73,
             "target": 3620.35, "lots": 0.12},
            {"type": "exit", "strategy": "prime",
             "time": "2026-12-16 21:30:00+07:00", "side": "SHORT",
             "outcome": "stop", "exit_price": 3648.73,
             "net_R": -1.04, "pnl_usd": -104, "entry": 3640.62,
             "entry_time": self.ENTRY_TIME, "stop": 3648.73,
             "target": 3620.35, "lots": 0.12, "paper_only": True,
             "demo_closed_early": {
                 "at": "2026-12-16T20:30:56+07:00",
                 "reason": "slippage_guard",
                 "slippage_r": 1.6317}}]
        (Path(self.tmp.name)
         / "demo_paper_trades.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in events))
        (Path(self.tmp.name) / "demo_state.json").write_text(
            json.dumps(w.empty_state()))
        text = daemon.session_recap_text("prime", date(2026, 12, 16))
        self.assertIn("paper-only (demo closed 20:30, "
                      "slippage guard)", text)
        charts = daemon.session_recap_charts(
            "prime", date(2026, 12, 16))
        self.assertIn("📄 1 paper-only", charts[0][0])


class TestMultiPosition(unittest.TestCase):
    """Multi-position entries (2026-12-18, Master B): any eligible
    setup may enter while other trades are open; binding limits
    are max 3 entries/day combined + $300 realised daily loss +
    max 3 trades open at once across days (open cap)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["DATA_DIR"] = self.tmp.name
        self._orig_bias = w.usd_bias
        w.usd_bias = lambda: (0, None)

    def tearDown(self):
        w.usd_bias = self._orig_bias
        os.environ.pop("DATA_DIR", None)
        self.tmp.cleanup()

    def _events(self):
        p = Path(self.tmp.name) / "demo_paper_trades.jsonl"
        if not p.exists():
            return []
        return [json.loads(l) for l in p.read_text().splitlines()
                if l.strip()]

    def _run(self, specs, state, now_at):
        import io
        from contextlib import redirect_stdout
        bars = [{"time": w.parse_dt(t), "open": o, "high": h,
                 "low": l, "close": c, "upper": 3601.0,
                 "lower": 3599.0, "atr": 5.0}
                for t, o, h, l, c in specs]
        buf = io.StringIO()
        with redirect_stdout(buf):
            w.advance_state(bars, state, w.parse_dt(now_at),
                            "7989720061", True)
        return buf.getvalue()

    @staticmethod
    def _asia_pending():
        return {"dir": 1, "strategy": "asia", "level": 3601.0,
                "atr": 5.0,
                "signal_time": "2026-12-07 09:45:00+07:00",
                "deadline": "2026-12-07 12:45:00+07:00",
                "disp_atr": None}

    def _state(self, asia_active=None, asia_pending=None):
        return {"last_bar": "2026-12-07 09:45:00+07:00",
                "strategies": {
                    "prime": {"pending": None, "active": []},
                    "asia": {"pending": asia_pending,
                             "active": asia_active or []}},
                "shadow": []}

    def test_same_strategy_concurrent_then_independent_exit(self):
        old = {"dir": 1, "strategy": "asia", "entry": 3550.0,
               "stop": 3500.0, "target": 3700.0, "stop_dist": 50.0,
               "entry_time": "2026-12-07 09:00:00+07:00",
               "bars_held": 1, "be_armed": False, "be_stop": None,
               "ctx": None}
        state = self._state(asia_active=[old],
                            asia_pending=self._asia_pending())
        out = self._run([
            ("2026-12-07T09:45:00+07:00", 3600, 3601, 3599, 3600),
            # Retest touch: second Asia entry while first is open.
            ("2026-12-07T10:00:00+07:00", 3610, 3611, 3599.5, 3600.5),
            # New trade stops (3595.5); old trade untouched.
            ("2026-12-07T10:15:00+07:00", 3600, 3601, 3595, 3596),
            ("2026-12-07T10:30:00+07:00", 3596, 3597, 3595, 3596),
        ], state, "2026-12-07T10:45:00+07:00")
        self.assertIn("ENTRY", out)
        self.assertIn("open trades now: 2", out)
        entries = [e for e in self._events() if e["type"] == "entry"]
        exits = [e for e in self._events() if e["type"] == "exit"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(len(exits), 1)
        self.assertEqual(exits[0]["entry_time"],
                         "2026-12-07 10:00:00+07:00")
        remaining = state["strategies"]["asia"]["active"]
        self.assertEqual([a["entry"] for a in remaining], [3550.0])

    def test_fourth_entry_same_day_blocked_by_cap(self):
        log = Path(self.tmp.name) / "demo_paper_trades.jsonl"
        log.write_text("".join(json.dumps(
            {"type": "entry", "strategy": "asia",
             "time": f"2026-12-07 0{h}:00:00+07:00",
             "side": "LONG", "entry": 3600.0}) + "\n"
            for h in (7, 8, 9)))
        state = self._state(asia_pending=self._asia_pending())
        out = self._run([
            ("2026-12-07T09:45:00+07:00", 3600, 3601, 3599, 3600),
            ("2026-12-07T10:00:00+07:00", 3610, 3611, 3599.5, 3600.5),
            ("2026-12-07T10:15:00+07:00", 3600, 3601, 3599, 3600),
        ], state, "2026-12-07T10:30:00+07:00")
        blocked = [e for e in self._events()
                   if e["type"] == "blocked"]
        self.assertEqual(len(blocked), 1)
        self.assertEqual(blocked[0]["reason"], "daily_cap")
        self.assertIn("daily cap", out)
        self.assertEqual(state["strategies"]["asia"]["active"], [])

    def test_daily_loss_cap_blocks_entry(self):
        log = Path(self.tmp.name) / "demo_paper_trades.jsonl"
        log.write_text(json.dumps(
            {"type": "exit", "strategy": "prime",
             "time": "2026-12-07 08:00:00+07:00", "side": "LONG",
             "outcome": "stop", "net_R": -3.1, "pnl_usd": -310,
             "entry": 3600.0,
             "entry_time": "2026-12-07 07:00:00+07:00"}) + "\n")
        state = self._state(asia_pending=self._asia_pending())
        self._run([
            ("2026-12-07T09:45:00+07:00", 3600, 3601, 3599, 3600),
            ("2026-12-07T10:00:00+07:00", 3610, 3611, 3599.5, 3600.5),
            ("2026-12-07T10:15:00+07:00", 3600, 3601, 3599, 3600),
        ], state, "2026-12-07T10:30:00+07:00")
        blocked = [e for e in self._events()
                   if e["type"] == "blocked"]
        self.assertEqual(len(blocked), 1)
        self.assertEqual(blocked[0]["reason"], "daily_loss_cap")
        self.assertEqual(state["strategies"]["asia"]["active"], [])

    def test_be_arms_per_trade_only(self):
        a = {"dir": 1, "strategy": "asia", "entry": 3600.0,
             "stop": 3590.0, "target": 3625.0, "stop_dist": 10.0,
             "entry_time": "2026-12-15 10:00:00+07:00",
             "bars_held": 0, "be_armed": False, "be_stop": None,
             "ctx": None}
        b = {"dir": 1, "strategy": "asia", "entry": 3650.0,
             "stop": 3600.0, "target": 3775.0, "stop_dist": 50.0,
             "entry_time": "2026-12-15 09:00:00+07:00",
             "bars_held": 0, "be_armed": False, "be_stop": None,
             "ctx": None}
        state = {"last_bar": "2026-12-15 10:00:00+07:00",
                 "strategies": {
                     "prime": {"pending": None, "active": []},
                     "asia": {"pending": None, "active": [b, a]}},
                 "shadow": []}
        import io
        from contextlib import redirect_stdout
        bars = [{"time": w.parse_dt("2026-12-15T10:15:00+07:00"),
                 "open": 3600.0, "high": 3621.0, "low": 3601.0,
                 "close": 3615.0, "upper": 9999.0, "lower": 0.0,
                 "atr": 5.0},
                {"time": w.parse_dt("2026-12-15T10:30:00+07:00"),
                 "open": 3615.0, "high": 3616.0, "low": 3614.0,
                 "close": 3615.0, "upper": 9999.0, "lower": 0.0,
                 "atr": 5.0}]
        with redirect_stdout(io.StringIO()):
            w.advance_state(bars, state,
                            w.parse_dt("2026-12-15T10:45:00+07:00"),
                            "7989720061", True)
        actives = state["strategies"]["asia"]["active"]
        self.assertEqual(len(actives), 2)
        by_entry = {t["entry"]: t for t in actives}
        self.assertTrue(by_entry[3600.0]["be_armed"])
        self.assertEqual(by_entry[3600.0]["be_stop"], 3602.0)
        self.assertFalse(by_entry[3650.0]["be_armed"])
        armed = [e for e in self._events() if e["type"] == "be_armed"]
        self.assertEqual(len(armed), 1)
        self.assertEqual(armed[0]["entry_time"],
                         "2026-12-15 10:00:00+07:00")

    def test_state_migration_single_active_to_list(self):
        state = w.normalize_state({
            "last_bar": None,
            "strategies": {
                "prime": {"pending": None, "active": {
                    "dir": 1, "entry": 3600.0,
                    "entry_time": "2026-12-07 18:00:00+07:00"}},
                "asia": {"pending": None, "active": None}}})
        self.assertEqual(
            len(state["strategies"]["prime"]["active"]), 1)
        self.assertEqual(state["strategies"]["asia"]["active"], [])
        import auto_trader as at
        tstate = at.normalize_tstate({
            "open_position": {"position_id": "1",
                              "strategy": "prime",
                              "entry_time": "2026-12-07 18:00:00+07:00"},
            "last_entry_time": "2026-12-07 18:00:00+07:00",
            "last_entry_strategy": "prime",
            "demo_closed_early": {
                "strategy": "asia",
                "entry_time": "2026-12-07 10:00:00+07:00",
                "reason": "slippage_guard"}})
        self.assertEqual(len(tstate["open_positions"]), 1)
        self.assertIn("prime|2026-12-07 18:00:00+07:00",
                      tstate["seen_entries"])
        self.assertIn("asia|2026-12-07 10:00:00+07:00",
                      tstate["demo_closed_early_marks"])

    def test_ws_close_one_of_two_positions(self):
        import ws_events as ws
        tstate = {"open_positions": [
            {"position_id": "111", "strategy": "prime",
             "entry_time": "2026-12-14 23:00:00+07:00",
             "side": "SHORT", "dir": -1, "paper_entry": 3677.9,
             "planned_stop": 3689.49, "planned_target": 3648.93,
             "lots": 0.08, "fill_price": 3669.321},
            {"position_id": "222", "strategy": "asia",
             "entry_time": "2026-12-15 10:00:00+07:00",
             "side": "LONG", "dir": 1, "paper_entry": 3600.0,
             "planned_stop": 3590.0, "planned_target": 3625.0,
             "lots": 0.1, "fill_price": 3600.0}]}
        (Path(self.tmp.name)
         / "trader_state_demo.json").write_text(json.dumps(tstate))
        (Path(self.tmp.name) / "demo_state.json").write_text(
            json.dumps(w.empty_state()))
        texts, photos = [], []
        now = w.parse_dt("2026-12-15T19:00:05+07:00")

        def handle(payload):
            return ws.handle_close_event(
                payload, "7989720061", now=now,
                send_fn=lambda t: texts.append(t) or True,
                photo_fn=lambda c, d, chat, dry, n: (
                    photos.append(c) or True))

        payload = {"event_type": "transaction_event",
                   "payload": {"deal": {
                       "position_id": "222", "entry": "out",
                       "price": "3625.0",
                       "profit": {"amount": "250"}}}}
        self.assertTrue(handle(payload))
        self.assertEqual(len(texts), 1)
        self.assertIn("🟡 ASIA", texts[0])
        self.assertTrue(w.demo_exit_notified(
            "2026-12-15 10:00:00+07:00", "asia"))
        self.assertFalse(w.demo_exit_notified(
            "2026-12-14 23:00:00+07:00", "prime"))
        # Repeat: deduped. Snapshot missing the other position
        # alerts that one too, independently.
        self.assertFalse(handle(payload))
        snap = {"event_type": "trading_state_snapshot",
                "payload": {"positions": []}}
        self.assertTrue(handle(snap))
        self.assertEqual(len(texts), 2)
        self.assertIn("🟢 PRIME", texts[1])
        self.assertTrue(w.demo_exit_notified(
            "2026-12-14 23:00:00+07:00", "prime"))

    @staticmethod
    def _open_trade(strategy, entry_time, entry=3550.0, stop=3500.0,
                    target=3700.0):
        tr = {"dir": 1, "strategy": strategy, "entry": entry,
              "stop": stop, "target": target,
              "stop_dist": entry - stop, "entry_time": entry_time,
              "bars_held": 10, "ctx": None}
        if strategy == "asia":
            tr.update({"be_armed": False, "be_stop": None})
        return tr

    def test_open_cap_blocks_fourth_across_days(self):
        # 3 open from earlier days (2 Prime + 1 Asia): today's
        # eligible Asia retest is blocked by the open cap even
        # though the daily entry cap is untouched.
        state = self._state(
            asia_active=[self._open_trade(
                "asia", "2026-12-04 10:00:00+07:00")],
            asia_pending=self._asia_pending())
        state["strategies"]["prime"]["active"] = [
            self._open_trade("prime", "2026-12-03 19:00:00+07:00"),
            self._open_trade("prime", "2026-12-04 20:00:00+07:00")]
        out = self._run([
            ("2026-12-07T09:45:00+07:00", 3600, 3601, 3599, 3600),
            ("2026-12-07T10:00:00+07:00", 3610, 3611, 3599.5, 3600.5),
            ("2026-12-07T10:15:00+07:00", 3600, 3601, 3599, 3600),
        ], state, "2026-12-07T10:30:00+07:00")
        blocked = [e for e in self._events()
                   if e["type"] == "blocked"]
        self.assertEqual(len(blocked), 1)
        self.assertEqual(blocked[0]["reason"], "open_cap")
        self.assertIn("open cap", out)
        self.assertIn("already 3 trades open", out)
        self.assertEqual(
            [e for e in self._events() if e["type"] == "entry"], [])
        self.assertEqual(len(w.all_actives(state)), 3)
        self.assertIsNone(state["strategies"]["asia"]["pending"])

    def test_open_cap_exit_frees_slot_same_bar(self):
        # One of the 3 open trades stops on the touch bar; exits
        # run before pending resolution, so the entry is allowed.
        state = self._state(
            asia_active=[self._open_trade(
                "asia", "2026-12-04 10:00:00+07:00",
                entry=3610.0, stop=3605.0, target=3650.0)],
            asia_pending=self._asia_pending())
        state["strategies"]["prime"]["active"] = [
            self._open_trade("prime", "2026-12-03 19:00:00+07:00"),
            self._open_trade("prime", "2026-12-04 20:00:00+07:00")]
        out = self._run([
            ("2026-12-07T09:45:00+07:00", 3600, 3601, 3599, 3600),
            # Low 3599.5 stops the Asia trade (3605) and touches
            # the pending level (3601): exit frees the slot.
            ("2026-12-07T10:00:00+07:00", 3610, 3611, 3599.5, 3600.5),
            ("2026-12-07T10:15:00+07:00", 3600, 3601, 3599.8, 3600),
        ], state, "2026-12-07T10:30:00+07:00")
        self.assertIn("ENTRY", out)
        self.assertIn("open trades now: 3 of 3 max", out)
        exits = [e for e in self._events() if e["type"] == "exit"]
        entries = [e for e in self._events() if e["type"] == "entry"]
        self.assertEqual(len(exits), 1)
        self.assertEqual(len(entries), 1)
        self.assertEqual(len(w.all_actives(state)), 3)

    def test_gate_open_cap_blocks_across_days(self):
        import auto_trader as at
        log = Path(self.tmp.name) / "demo_paper_trades.jsonl"
        opens = [
            {"type": "entry", "strategy": "prime",
             "time": "2026-12-03 19:00:00+07:00", "side": "LONG",
             "entry": 3600.0},
            {"type": "entry", "strategy": "prime",
             "time": "2026-12-04 20:00:00+07:00", "side": "LONG",
             "entry": 3600.0},
            {"type": "entry", "strategy": "asia",
             "time": "2026-12-04 10:00:00+07:00", "side": "LONG",
             "entry": 3600.0}]
        log.write_text("".join(json.dumps(e) + "\n" for e in opens))
        order = {"symbol": "XAUUSD", "side": "buy", "volume": 0.1,
                 "entry": 3600.0, "stop": 3590.0, "target": 3625.0,
                 "time": "2026-12-07 19:00:00+07:00",
                 "strategy": "prime"}
        cfg = json.loads((HERE / "risk_gate"
                          / "gate_config.json").read_text())
        res = at.gate_check([order], cfg, paper_log=str(log),
                            today="2026-12-07")
        self.assertEqual(res["open_positions"], 3)
        self.assertEqual(res["results"][0]["verdict"], "BLOCK")
        self.assertTrue(any("open cap" in r
                            for r in res["results"][0]["reasons"]))
        # One closes: 2 open, entry allowed again.
        log.write_text("".join(json.dumps(e) + "\n" for e in opens)
                       + json.dumps(
                           {"type": "exit", "strategy": "asia",
                            "time": "2026-12-07 10:00:00+07:00",
                            "side": "LONG", "outcome": "target",
                            "pnl_usd": 250, "entry": 3600.0,
                            "entry_time":
                                "2026-12-04 10:00:00+07:00"}) + "\n")
        res = at.gate_check([order], cfg, paper_log=str(log),
                            today="2026-12-07")
        self.assertEqual(res["open_positions"], 2)
        self.assertEqual(res["results"][0]["verdict"], "PASS")

    def test_gate_open_trade_no_longer_blocks_but_cap_does(self):
        import auto_trader as at
        log = Path(self.tmp.name) / "demo_paper_trades.jsonl"
        log.write_text(json.dumps(
            {"type": "entry", "strategy": "prime",
             "time": "2026-12-07 18:00:00+07:00", "side": "LONG",
             "entry": 3600.0}) + "\n")
        order = {"symbol": "XAUUSD", "side": "buy", "volume": 0.1,
                 "entry": 3600.0, "stop": 3590.0, "target": 3625.0,
                 "time": "2026-12-07 19:00:00+07:00",
                 "strategy": "prime"}
        cfg = json.loads((HERE / "risk_gate"
                          / "gate_config.json").read_text())
        res = at.gate_check([order], cfg, paper_log=str(log),
                            today="2026-12-07")
        self.assertEqual(res["results"][0]["verdict"], "PASS")
        # Three entries already today: the 4th is capped.
        log.write_text("".join(json.dumps(
            {"type": "entry", "strategy": "prime",
             "time": f"2026-12-07 {h}:00:00+07:00",
             "side": "LONG", "entry": 3600.0}) + "\n"
            for h in (18, 19, 20)))  # distinct: 3 open + 3 today
        res = at.gate_check([order], cfg, paper_log=str(log),
                            today="2026-12-07")
        self.assertEqual(res["results"][0]["verdict"], "BLOCK")
        self.assertTrue(any("daily limit" in r
                            for r in res["results"][0]["reasons"]))
        self.assertTrue(any("open cap" in r
                            for r in res["results"][0]["reasons"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
