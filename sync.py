#!/usr/bin/env python3
"""State sync: phone -> VM fallback, and back.

Problem: if the phone goes down mid-trade, the VM fallback needs the
phone's latest pending/active state. The state lives in small files in
$DATA_DIR, so the phone pushes a snapshot of them after every
successful run.

Chosen approach (simplest reliable one):
  * The phone daemon calls build_snapshot() after each successful run
    and writes $DATA_DIR/sync_snapshot.json -- a single JSON bundle of
    the state/log files, with a version (sha256 of demo_state.json) and
    an updated_at timestamp. No credentials, no tokens, no env values
    are ever included: only the allow-listed files below.
  * If STATE_SYNC_REPO and STATE_SYNC_TOKEN are set, push_snapshot()
    pushes that bundle (plus the individual files) to the `data`
    branch of a SEPARATE private repo (not the code repo, so it never
    fights Homedroid's own redeploy pulls). The token is used only in
    the git URL in memory and is never logged.
  * The VM watchdog pulls that branch before taking over (pull_snapshot)
    and restores the files into its $DATA_DIR, but only if the snapshot
    version is newer than the local state. Handover is at a bar
    boundary (see README / watchdog.py).

What is implemented here: build_snapshot() + write_snapshot() +
push_snapshot() / pull_snapshot() (env-gated, best-effort).
What is NOT done in this prep step: creating the data repo, putting
STATE_SYNC_* env vars on the phone, or wiring the watchdog hook on
the VM. Those are deployment steps (see README, "Fallback").
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

# Allow-list only. Anything credential/token-like is NEVER synced.
STATE_FILES = [
    "demo_state.json",
    "demo_paper_trades.jsonl",
    "eurusd_bias_cache.json",
    "trader_state_demo.json",
    "auto_trades_demo.jsonl",
    # Bot memory: the trade journal (setups/entries/exits/blocks with
    # FVG/OB/displacement context). Synced so Muse can review it and
    # update the brain file. Trade data only, no credentials.
    "trade_journal.jsonl",
    # Live candles: the fetched XAUUSD M15 bars, appended as they
    # arrive (see exness_watcher.save_candles). The growing live
    # dataset for future analysis. OHLCV only, no credentials.
    "xauusd_m15_candles.jsonl",
]
FORBIDDEN_SUBSTRINGS = ("credential", "token", ".env", "private_key",
                        "api_key", "chart_img")


def _is_allowed(name):
    low = name.lower()
    return not any(s in low for s in FORBIDDEN_SUBSTRINGS)


def state_version(data_dir):
    """sha256 (first 16 hex) of demo_state.json, or None if absent."""
    p = Path(data_dir) / "demo_state.json"
    try:
        return hashlib.sha256(p.read_bytes()).hexdigest()[:16]
    except OSError:
        return None


def build_snapshot(data_dir):
    """Bundle the allow-listed state/log files. Returns a dict with
    version, updated_at and per-file contents (JSON parsed where
    possible, raw lines for .jsonl). Never includes credentials."""
    data_dir = Path(data_dir)
    files = {}
    for name in STATE_FILES:
        if not _is_allowed(name):
            continue
        p = data_dir / name
        if not p.exists():
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        if name.endswith(".json"):
            try:
                files[name] = json.loads(text)
            except ValueError:
                files[name] = text
        else:
            files[name] = [ln for ln in text.splitlines() if ln.strip()]
    return {
        "version": state_version(data_dir),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "files": files,
    }


def write_snapshot(data_dir):
    snap = build_snapshot(data_dir)
    out = Path(data_dir) / "sync_snapshot.json"
    out.write_text(json.dumps(snap, indent=2), encoding="utf-8")
    return snap


def _git(args, cwd, env=None):
    e = dict(os.environ)
    e.pop("GIT_ASKPASS", None)
    if env:
        e.update(env)
    return subprocess.run(["git"] + args, cwd=str(cwd), env=e,
                          capture_output=True, text=True, timeout=120)


def _repo_url(repo, token):
    """HTTPS + token URL, or an SSH URL unchanged (auth via key file)."""
    if repo.startswith("git@") or repo.startswith("ssh://"):
        return repo
    return repo.replace("https://", f"https://{token}@") if token else repo


def _ssh_env():
    """GIT_SSH_COMMAND for SSH repos, from STATE_SYNC_SSH_KEY (0600)."""
    key = os.environ.get("STATE_SYNC_SSH_KEY", "").strip()
    if not key:
        return {}
    return {"GIT_SSH_COMMAND": f"ssh -i {key} -o IdentitiesOnly=yes "
                               "-o StrictHostKeyChecking=accept-new"}


def push_snapshot(data_dir, repo=None, token=None, branch="data"):
    """Push the snapshot to the data repo's `branch`. Env-gated:
    needs STATE_SYNC_REPO and STATE_SYNC_TOKEN. Returns (ok, message).
    The token is never printed. Best-effort: callers must not fail a
    watcher run because sync failed."""
    repo = repo or os.environ.get("STATE_SYNC_REPO", "").strip()
    token = token or os.environ.get("STATE_SYNC_TOKEN", "").strip()
    ssh = repo.startswith("git@") or repo.startswith("ssh://")
    if not repo or (not token and not ssh):
        return False, "sync not configured (STATE_SYNC_REPO/STATE_SYNC_TOKEN unset)"
    snap = write_snapshot(data_dir)
    tmp = Path(tempfile.mkdtemp(prefix="xau_sync_"))
    try:
        url = _repo_url(repo, token)
        env = _ssh_env()
        r = _git(["clone", "--quiet", "--branch", branch, "--single-branch",
                  url, "repo"], cwd=tmp, env=env)
        if r.returncode != 0:
            # Branch may not exist yet: clone default, then create it.
            r = _git(["clone", "--quiet", url, "repo"], cwd=tmp, env=env)
            if r.returncode != 0:
                return False, "git clone failed"
            _git(["checkout", "--orphan", branch], cwd=tmp / "repo", env=env)
        work = tmp / "repo"
        (work / "sync_snapshot.json").write_text(
            json.dumps(snap, indent=2), encoding="utf-8")
        for name, content in snap["files"].items():
            p = work / name
            if name.endswith(".json"):
                p.write_text(json.dumps(content, indent=2), encoding="utf-8")
            else:
                p.write_text("\n".join(content) + ("\n" if content else ""),
                             encoding="utf-8")
        _git(["add", "-A"], cwd=work, env=env)
        # Fresh clones (phone container, bare VMs) often have no git
        # identity configured; without one `git commit` fails and the
        # push silently reports "nothing new". Set a local identity.
        _git(["config", "user.name", "xau-demo-watcher"], cwd=work, env=env)
        _git(["config", "user.email", "xau-sync@localhost"], cwd=work, env=env)
        r = _git(["commit", "--quiet", "-m",
                  f"state sync {snap['version']} {snap['updated_at']}"], cwd=work, env=env)
        if r.returncode != 0:
            return True, "nothing new to sync"
        r = _git(["push", "--quiet", "origin", branch], cwd=work, env=env)
        if r.returncode != 0:
            return False, "git push failed"
        return True, f"synced version {snap['version']}"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def pull_snapshot(data_dir, repo=None, token=None, branch="data"):
    """Pull the latest snapshot from the data repo and restore it into
    data_dir, but only if its version is newer than the local state.
    Returns (ok, message). Env-gated like push_snapshot."""
    repo = repo or os.environ.get("STATE_SYNC_REPO", "").strip()
    token = token or os.environ.get("STATE_SYNC_TOKEN", "").strip()
    ssh = repo.startswith("git@") or repo.startswith("ssh://")
    if not repo or (not token and not ssh):
        return False, "sync not configured (STATE_SYNC_REPO/STATE_SYNC_TOKEN unset)"
    tmp = Path(tempfile.mkdtemp(prefix="xau_sync_"))
    try:
        url = _repo_url(repo, token)
        env = _ssh_env()
        r = _git(["clone", "--quiet", "--branch", branch, "--single-branch",
                  url, "repo"], cwd=tmp, env=env)
        if r.returncode != 0:
            return False, "git clone failed"
        snap_path = tmp / "repo" / "sync_snapshot.json"
        if not snap_path.exists():
            return False, "no snapshot in data repo"
        snap = json.loads(snap_path.read_text(encoding="utf-8"))
        local_ver = state_version(data_dir)
        if snap.get("version") and snap["version"] == local_ver:
            return True, "local state already current"
        data_dir = Path(data_dir)
        data_dir.mkdir(parents=True, exist_ok=True)
        for name, content in snap.get("files", {}).items():
            if not _is_allowed(name) or "/" in name or ".." in name:
                continue
            p = data_dir / name
            if name.endswith(".json"):
                p.write_text(json.dumps(content, indent=2), encoding="utf-8")
            else:
                p.write_text("\n".join(content) + ("\n" if content else ""),
                             encoding="utf-8")
        return True, f"restored version {snap.get('version')}"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="State sync snapshot/push/pull")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("snapshot")
    sub.add_parser("push")
    sub.add_parser("pull")
    a = ap.parse_args()
    from exness_client import data_dir as _dd
    dd = _dd()
    if a.cmd == "snapshot":
        print(json.dumps(build_snapshot(dd), indent=2)[:2000])
    elif a.cmd == "push":
        print(push_snapshot(dd))
    else:
        print(pull_snapshot(dd))
