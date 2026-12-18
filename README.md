# XAU/USD demo watcher — Homedroid edition

DEMO ONLY. This package watches XAU/USD on the **demo** account
#30000281018 and places demo orders (fake money) when the rule fires.
It never touches the real Cent account — that account, its
credentials and its config are not in this package at all, and
`auto_trader.py` refuses to run unless both the config account and
the credentials account are the demo account.

## Rule (v13 + parallel Asia + Asia breakeven+lock experiment)

Donchian-30 M15 breakout close, retest within 12 bars, enter at the
retest bar's close. Stop 1.0x ATR(14), target 2.5x stop, **no max
 hold** (20-bar timeout removed 2026-12-18, Master B decision:
exit only on stop/target, plus Asia breakeven+lock; a position may
stay open across sessions/weekend), **multi-position entries**
(2026-12-18, Master B: any eligible setup may enter while other
trades are open — same or other strategy — subject to max 3
entries/day combined, $300 realised daily loss, and **max 3 trades
open at once across days** (open cap, same evening: the daily cap
alone let Friday's 3 open trades stack with Monday's 3, ~$600
risk; entry alerts show the open count, blocked entries log
`open_cap`), so open risk stays ~3x$100),
$100 risk/trade, lots floored (never rounded up). USD-bias filter:
only trade with the dollar trend (EUR/USD daily close vs 10-day MA,
prior-day read from the demo Exness feed; longs only when EUR/USD
above its MA, shorts only when below).

Two parallel strategies, same rule, separate tagged tracking,
combined caps (max 3 entries/day, $300 daily loss, max 3 open): **PRIME** entries 18:00–24:00 Mon–Fri Asia/Phnom_Penh
(original rule, the real-money gate strategy, claims breakouts
first) and **ASIA** entries 07:00–16:00 (experiment, thin
out-of-sample backtest; judged on its own record). Prime backtest:
+51.7R, 118 trades, 48.3% win, PF 1.89, DD 5.4R. Asia backtest:
+39.6R, 150 trades, out-of-sample +3.5R, DD 12.2R.

**Asia breakeven+lock experiment** (approved 2026-12-14, first
session 2026-12-15, ASIA ONLY — Prime never arms): when a closed
bar's extreme reaches +2R, the Asia stop moves to entry +0.2R from
the next bar (target unchanged, no max hold; both-touch bar = stop
first). Backtest Asia +45.7R vs +39.6R but in-sample margin 0.1R
and the same rule fails Prime, so it is an experiment, not proven.
After a `breakeven_lock` exit the trade is shadow-tracked under the
old fixed exit (`shadow_exit` event, never counted as a trade) so
the review — after 20 Asia closed trades or 2027-01-11 — compares
Asia net R vs shadow net R on identical entries; keep only if
ahead, else revert. When the lock arms, the trader moves the demo
stop to the lock price server-side (PATCH the attached `sltp` order,
both SL+TP sent with TP preserved — verified live on demo
2026-12-14, watcher v1.1.4) and verifies via snapshot; on failure it
falls back to closing via API on the paper `breakeven_lock` exit.

**Fill slippage guard + fill-relative SL/TP** (approved 2026-12-15,
watcher v1.1.8, after the first live demo fill slipped 0.74R and
stretched real risk $92.72 → $161 with RR ~1.0): every demo order
records its actual fill (`open_price` from the snapshot) and
slippage vs the paper entry in trader state/log (`fill_recorded`).
A NEW order whose |slippage| exceeds 0.3R (stop distance) is closed
immediately (`slippage_close`; paper record unchanged, no re-entry);
smaller slippage beyond $0.05 re-anchors SL/TP to the fill price at
the planned distances (`fill_adjusted`, sltp-order PATCH + snapshot
verify), restoring planned risk/RR. Existing open positions are
reconciled the same way each cycle, idempotently (`fill_adjusted`
flag), and are never guard-closed retroactively; when the Asia lock
is armed the lock stop wins and only the target is re-anchored.
PATCH/verify failure keeps the original SL/TP, warns once, and
retries next cycle. Dry-run logs `would_adjust` /
`would_close_slippage` and writes nothing.

**Paper-only exit labelling** (v1.1.11, 2026-12-16): when the
slippage guard closes the demo position early, the trader writes a
`demo_closed_early` marker (entry time, strategy, close time,
reason, slippage R) into trader state. The paper trade keeps
running for the record, and its later exit (and Asia BE-arm) alert
is labelled **PAPER ONLY** with the demo close time/reason — never
readable as a late Exness stop. Exit chart caption, session recap
and morning digest lines/captions also mark the trade paper-only;
the exit log/journal carry `paper_only` + `demo_closed_early`.
WS instant-exit dedupe is unchanged (the instant alert already
covered the real close).

**Chart snapshots** (approved 2026-12-14, watcher v1.1.5; event
drawings v1.1.7): after a setup, progress (candle 6), entry,
breakeven-lock or exit alert is actually sent — stale-suppressed
alerts get none — the phone fetches a 15m `OANDA:XAUUSD` chart PNG
from chart-img and sends it as a Telegram photo with the event
drawn on it and a strategy-tagged caption. **No volume indicator**
(Master B, 2026-12-14). Drawings: setup = bold blue WAITING line +
dotted stop/target previews; progress = waiting line; entry =
Long/Short Position box (real entry/stop/target from the breakout
candle); Asia BE-lock = original position box + orange LOCK order
line (the lock is never the position stop — chart-img 422s that);
exit = original position box + EXIT order line, green/red by R
sign. Blocked/expired/outside-session stay text-only. Reporting
charts: the session recap (Asia 16:15–18:00, Prime 00:15–02:00)
and morning digest (Tue–Sat 08:00) each follow their text with
charts of ALL that day's Asia+Prime closed+open trades as position
boxes, chunked 3 per photo (free-plan studies+drawings limit;
"part 1/2" captions) so no trade is dropped, plain chart when
quiet (v1.1.9).
The recap is marked sent on text success — a photo failure never
blocks or resends it. Invalid drawing levels fall back to a plain
chart. Visual context only (OANDA feed, not Exness; never a signal
input), phone-side so no VM agent wake-up is spent. Fail-open: no
key, cap reached, or fetch/send failure never affects the text
alert or trading. Key: env `CHART_IMG_API_KEY`, else file
`$DATA_DIR/.chart_img_key` (deployment env is frozen at creation, so
the file is the expected route — put the key alone in that file).
Phone cap 20/day of the free plan's 50 (counter
`$DATA_DIR/chart_snapshots.json`), leaving headroom for on-demand
charts. The key file is never synced (sync is allow-list only).
Utilization is visible on `/health` (watcher v1.1.6):
`chart_key_present` (bool — never the key value),
`chart_snapshots_today`, `chart_snapshots_cap` (20), and
`chart_last_snapshot_at` (last successful fetch, persisted in the
counter file alongside `{date, count}`). Health computation is
fail-open: a corrupt/missing counter or unreadable key file
degrades to `false`/`0`/`null` and never breaks `/health`.

## Files

| File | What it is |
|---|---|
| `main.py` | Loop daemon: every 15 min (wakes M15 boundary +45s so the just-closed bar processes same cycle, v1.1.10; prime 17:45–00:15 Mon–Fri + Sat 00:00–00:15 tail) runs watcher then trader; Tue–Sat 08:00 runs the morning digest; serves `/health` on `$PORT` (default 3000). |
| `exness_watcher.py` | v13 state machine, stdlib-only port of the VM watcher (no pandas). |
| `auto_trader.py` | Demo trader + risk gate, DEMO-guarded. |
| `ws_events.py` | Server Events WebSocket instant TP/SL alerts (v1.1.9): stdlib RFC 6455 client, DEMO-only, fail-open; dedupe marker `demo_exit_notified` in trader state suppresses the duplicate 15-min paper exit alert. Health: `ws_connected`, `ws_last_event_at`. |
| `exness_client.py` | Exness API client (Ed25519 signing, GET retry x3, writes never retried). |
| `telegram.py` | Direct `api.telegram.org/bot<token>/sendMessage` + `sendPhoto` sender. |
| `risk_gate/check.py` + `risk_gate/gate_config.json` | Pre-trade risk gate ($100 risk, $2 min stop, 1:2 RR, multi-position max 3 open, prime hours, max 3/day, $300 daily loss cap). |
| `config_demo.json` | Demo config (account 30000281018, USD, $100 risk, mode live). |
| `sync.py` | State-sync snapshot/push/pull for the VM fallback. |
| `watchdog.py` | VM-side fallback watchdog (lightweight, no LLM). |
| `tests/test_watcher_logic.py` | Equivalence + safety tests (see below). |
| `requirements.txt` | `cryptography` only (Exness signing). Everything else is stdlib. |

## Environment variables

| Var | Required | Notes |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | yes (live) | Bot token for direct Telegram sends. Never commit it; set it as a Homedroid Deployment env var. |
| `TELEGRAM_CHAT_ID` | no | Default `7989720061`. |
| `EXNESS_CREDENTIALS_FILE` | yes (live) | Path to the demo credentials file (mode 0600, demo account only). If unset, looks in `$DATA_DIR/.credentials_demo`, then next to the code. |
| `DATA_DIR` | no | Persistent data dir. Default `~/.xau-demo-watcher`. **Must be outside the code/deployment dir** so a redeploy does not wipe state/log. See below. |
| `PORT` | no | Health endpoint port. Homedroid passes `$PORT` itself; default 3000. |
| `STATE_SYNC_REPO` / `STATE_SYNC_TOKEN` | no | Data-repo URL + push token for state sync (fallback). Unset = sync writes a local snapshot only, no push. |
| `HEALTH_URL` | no (watchdog) | Phone `/health` URL for the VM watchdog. |
| `CHART_IMG_API_KEY` | no | chart-img key for event/recap/digest chart photos. Unset = read `$DATA_DIR/.chart_img_key`; both absent = snapshots off. Never commit it. |
| `FALLBACK_PORT` | no (watchdog) | Port for a VM fallback run's health server (default 3001). |

No credential or token value is in this repo. `.gitignore` excludes
`.env`, `*credentials*`, all state/log files, and `__pycache__`.

## Run locally

```bash
pip install -r requirements.txt
export DATA_DIR=/tmp/xau-test-data          # test only; use a persistent path live
export TELEGRAM_BOT_TOKEN=...               # live only; omit for --dry-run
export EXNESS_CREDENTIALS_FILE=/path/to/.credentials_demo   # live only, mode 0600
python3 main.py --dry-run --once            # one check, no Telegram, no orders
python3 main.py --dry-run                   # loop + health on :3000
curl localhost:3000/health
```

Dry-run mode prints `[ALERT] ...` and `[TELEGRAM] ...` instead of
sending, and the trader logs `would_place` instead of placing.
Live mode still needs the demo credentials + Telegram token; without
them the watcher fails cleanly (exit 1, no orders, no alerts).

## Homedroid Deployment setup (still to do — not part of this prep)

1. In Homedroid: Deployments → New deployment → From Git, repo
   `xau-demo-watcher` (private), branch `main`, Runtime Python,
   Start command `python3 main.py`, Port `3000`.
   Turn ON "Redeploy when the branch changes" — that is the
   auto-update: a strategy change pushed to `main` is pulled and
   redeployed by Homedroid within ~5 minutes, no manual step.
2. Environment variables in the Deployment: `TELEGRAM_BOT_TOKEN`,
   `TELEGRAM_CHAT_ID`, `EXNESS_CREDENTIALS_FILE` (or copy the demo
   credentials file into `$DATA_DIR` via SFTP, mode 0600),
   `DATA_DIR`, `STATE_SYNC_REPO`, `STATE_SYNC_TOKEN`.
   Set them in the Homedroid dashboard, never in the repo.
3. Publish the health endpoint: add a tunnel hostname for the
   deployment (e.g. `xau-health.bunthoeurn-dim.site` → the deployment
   port). The `/health` payload has no credentials, prices or account
   details — only run timing and pending/active booleans — so
   publishing it is safe. The VM watchdog polls this URL.
4. **DATA_DIR persistence — verify before cutover (open question):**
   `DATA_DIR` must survive a Homedroid redeploy. The default
   `~/.xau-demo-watcher` is the phone user's home folder (Homedroid
   Files), which is expected to persist, but this has NOT been proven
   on this phone yet. Before cutover: deploy once, write a marker
   file into `DATA_DIR`, trigger a redeploy (empty commit), and check
   the marker is still there. If it is wiped, set `DATA_DIR` to a
   Homedroid Files path that is known persistent, or store state in
   the data repo (sync.py) as the source of truth. Do not cut over
   until this is proven.
5. Cutover (phone-primary, VM-fallback — not phone-only): migrate
   the live `demo_state.json` / `demo_paper_trades.jsonl` from the VM
   into the phone's `DATA_DIR`, dry-run one prime session on the
   phone with the VM cron paused, then keep the VM cron as fallback
   (see below). Never run phone and VM live at the same time.

## Fallback: phone down → VM kicks in

Design, not phone-only cutover. The VM cron `xau-demo-trader` stays
ENABLED as the fallback path; the cutover is phone-primary with
VM-fallback.

**How the VM knows the phone is down.** The phone daemon's
`/health` reports `last_run`, `last_successful_run`, `last_bar`,
`pending` / `active` (booleans) and `active_count` (open trades, multi-position), plus `state_version` (sha256 of
`demo_state.json`) and `state_updated_at` (state-file mtime). An
external check can tell it is stale from those fields alone. It
also reports chart-snapshot utilization (`chart_key_present`,
`chart_snapshots_today`, `chart_snapshots_cap`,
`chart_last_snapshot_at`) — counts and timestamps only, never the
key.

**How the fallback is triggered without burning tokens.**
The current VM cron is a Muse agent run every 15 minutes (96 runs a
day, mostly silent) — that is the token burn this move is meant to
kill. The fallback does NOT use an agent cron. Instead a lightweight
watchdog script (`watchdog.py`, plain Python, no LLM) polls
`/health` every 5 minutes during prime hours only. Each poll costs
~0 tokens. It only does real work when the phone is stale:
stale = no successful run in >30 min during prime hours, or the
endpoint unreachable for 2 consecutive polls. Outside prime hours
the phone is allowed to be idle — a stale reading then is not a
failure. When stale, the watchdog (a) pulls the latest state
snapshot, (b) runs one watcher+trader pass locally (`main.py --once`),
and (c) sends a Telegram alert "phone watcher stale — VM fallback
taking over". Muse is only woken if the watchdog itself fails twice
in a row (existing escalation pattern) or by Naomi — not per poll.

**Hand-back.** When `/health` is fresh for 2 consecutive polls AND
the phone's `state_version` is >= the VM's, the watchdog stops
running fallback passes and the phone resumes as primary. The VM
then pulls the latest snapshot (read-only) so its copy stays current.

**Guard against double-running.** Only one side is ever active:
- A lock file `watchdog_state.json` in `$DATA_DIR` records who is
  primary (`phone` / `vm`) and the last transition.
- Handover happens only at a quarter-hour bar boundary: the side
  taking over waits for the next M15 boundary before its first check.
- The side taking over must first load the other side's latest
  state/log (pull the data-repo snapshot; see State sync) before
  its first check, so it does not re-process bars or re-enter a
  trade that is already open.
- Second layer: demo orders use idempotency keys
  `auto-{entry_time}-{side}`, and the trader snapshots the demo
  account first — if a position is already open it skips instead of
  placing a second one.

**State sync problem.** If the phone goes down mid-trade, the VM
fallback needs the phone's latest pending/active state — the VM's
own copy may be hours old. Chosen approach (simplest reliable):
the phone pushes its state after every successful run to a
SEPARATE private repo (`xau-demo-watcher-data`, `data` branch —
separate from the code repo, so it never fights Homedroid's own
redeploy pulls). The push is a single bundle
(`sync_snapshot.json` + the individual state/log files), versioned
by the sha256 of `demo_state.json`. The VM pulls that branch before
taking over and restores the files only if the snapshot version is
newer than its local state. The bundle contains ONLY the
allow-listed files (`demo_state.json`, `demo_paper_trades.jsonl`,
`eurusd_bias_cache.json`, `trader_state_demo.json`,
`auto_trades_demo.jsonl`) — never credentials, tokens, env values,
or account keys. Implemented in this prep step: `sync.py`
`build_snapshot()` / `write_snapshot()` / `push_snapshot()` /
`pull_snapshot()`, called by `main.py` after every successful run
(best-effort — a sync failure never fails a watcher run), and
`watchdog.py` `decide()` / `run_fallback_once()`.
Still to do: create the data repo, set `STATE_SYNC_REPO` /
`STATE_SYNC_TOKEN` on the phone and on the VM, install the watchdog
as a 5-minute hook/script on the VM, and prove a phone-down →
VM-takeover → phone-recovery hand-back in a dry run before cutover.

## Safety

- DEMO ONLY: `auto_trader.py` refuses unless config account AND
  credentials account are `30000281018`, and config currency is USD.
  No real-account config or credentials are in this package.
- Writes (orders) are never retried; reads retry x3 (5s/10s).
- Telegram sends are direct; the token is never printed or logged.
- The risk gate runs in-process on every demo order, same rules as
  the VM (`$100` risk, `$2` min stop, 1:2 RR, multi-position, prime
  hours, max 3/day, `$300` daily loss cap).

## Tests

```bash
python3 -m pytest tests/test_watcher_logic.py -v   # or: python3 tests/test_watcher_logic.py
```

Tests cover: Donchian/ATR values vs the pandas original on
historical Exness M15 bars; a synthetic setup → retest → entry →
target-exit walk; the demo-account guard refusing a non-demo config;
the sync snapshot excluding credential files; and the watchdog
stale-decision logic (fresh / stale / unreachable / outside prime).
Live-feed tests are dry-run only and need demo credentials; see the
test file header. Market is closed Sat/Sun — a live dry-run then
will initialise state and report "no new bars", which is expected.
