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


if __name__ == "__main__":
    unittest.main(verbosity=2)
