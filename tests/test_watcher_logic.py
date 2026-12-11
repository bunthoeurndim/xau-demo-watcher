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
        w.advance_state(ind, state, now, "7989720061", True)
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
        now = w.parse_dt("2026-12-04T23:30:00+07:00")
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
            w.advance_state(ind, state, now, "7989720061", True)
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
            w.advance_state(ind, state, now, "7989720061", True)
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
        self.assertEqual(m.get("version"), "1.0.0")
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
    one end-of-prime quiet note only on a fully quiet night that the
    bot ran through. State lives in DATA_DIR/alive_notes.json."""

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
        self.assertIn("brain v1.0.0", text)
        self.assertIn("prime 18:00", text)
        self.assertEqual(len(self.sent), 1)
        notes = json.loads((Path(self.tmp.name)
                            / "alive_notes.json").read_text())
        self.assertEqual(notes["evening"], "2026-12-07")
        self.assertTrue(notes["prime_start_sent"])
        # Later prime runs, the tail, and a "restart" (same DATA_DIR,
        # state re-read from disk) must not resend.
        self.assertIsNone(self.prime_start(
            datetime(2026, 12, 7, 18, 15, tzinfo=w.PP)))
        self.assertIsNone(self.prime_start(
            datetime(2026, 12, 8, 0, 0, tzinfo=w.PP)))
        self.assertIsNone(self.prime_start(
            datetime(2026, 12, 7, 18, 30, tzinfo=w.PP)))
        self.assertEqual(len(self.sent), 1)

    def test_quiet_note_on_quiet_night(self):
        self.prime_start()
        self.write_state("2026-12-08 00:15:00+07:00")
        self.write_log([])  # no events at all
        text = daemon.maybe_alive_notes(self.TUE_0030, dry_run=False,
                                        send_fn=self.rec)
        self.assertIsNotNone(text)
        self.assertIn("No setups tonight", text)
        self.assertIn("ran fine", text)
        self.assertIn("processed 26 bars", text)
        self.assertEqual(len(self.sent), 2)
        # Second run after prime must not resend.
        self.assertIsNone(daemon.maybe_alive_notes(
            datetime(2026, 12, 8, 0, 45, tzinfo=w.PP), dry_run=False,
            send_fn=self.rec))
        self.assertEqual(len(self.sent), 2)

    def test_quiet_note_skipped_when_night_had_setup(self):
        self.prime_start()
        self.write_state("2026-12-08 00:15:00+07:00")
        self.write_log([{"type": "setup", "time": "2026-12-07 20:00:00+07:00",
                         "side": "LONG", "level": 3790.0, "atr": 9.2}])
        self.assertIsNone(daemon.maybe_alive_notes(
            self.TUE_0030, dry_run=False, send_fn=self.rec))
        self.assertEqual(len(self.sent), 1)  # only the prime-start note
        # Resolved: must not send on later runs either.
        self.assertIsNone(daemon.maybe_alive_notes(
            datetime(2026, 12, 8, 0, 45, tzinfo=w.PP), dry_run=False,
            send_fn=self.rec))
        self.assertEqual(len(self.sent), 1)

    def test_quiet_note_skipped_when_bot_died_mid_evening(self):
        self.prime_start()
        # Last bar 19:45 -- the bot stopped mid-evening, so "ran fine"
        # would be misleading even though no events were logged.
        self.write_state("2026-12-07 19:45:00+07:00")
        self.write_log([])
        self.assertIsNone(daemon.maybe_alive_notes(
            self.TUE_0030, dry_run=False, send_fn=self.rec))
        self.assertEqual(len(self.sent), 1)

    def test_corrupt_state_file_fails_open(self):
        (Path(self.tmp.name) / "alive_notes.json").write_text("{not json")
        text = self.prime_start()
        self.assertIsNotNone(text)
        self.assertIn("Watching tonight", text)
        notes = json.loads((Path(self.tmp.name)
                            / "alive_notes.json").read_text())
        self.assertTrue(notes["prime_start_sent"])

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
        self.assertIsNone(daemon.maybe_alive_notes(
            datetime(2026, 12, 7, 12, 0, tzinfo=w.PP), dry_run=False,
            send_fn=self.rec))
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
            # Outside the evening window: must not count.
            {"type": "setup", "time": "2026-12-07 17:00:00+07:00",
             "side": "LONG", "level": 3790.0, "atr": 9.2},
            # Not a setup/entry/exit/block: must not count.
            {"type": "retest_expired", "time": "2026-12-07 22:00:00+07:00",
             "side": "LONG", "level": 3790.0},
        ])
        self.assertEqual(daemon.count_evening_events(ev), 2)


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
        self.assertEqual(len(saved), 119,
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
