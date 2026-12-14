#!/usr/bin/env python3
"""Exness Trader API client (read + trade), signing proven byte-exact
against the official RFC 8032 test vector.

Ported from the VM watcher: logic identical, paths portable.
Credentials live ONLY in a credentials file (mode 0600) and are never
printed or logged. Resolution order for the credentials file:
  1. explicit path argument to load_credentials()
  2. EXNESS_CREDENTIALS_FILE env var
  3. $DATA_DIR/.credentials_demo
  4. .credentials_demo next to this file
The access-point cache lives in $DATA_DIR/access_point.json so a
redeploy does not wipe it (it is re-discoverable anyway).

Verified endpoints (exness-api.com OpenAPI):
  GET  /v1/trading/access-point?account_id=...
  GET  /v1/configuration/accounts/{id}/account
  GET  /v1/configuration/accounts/{id}/instruments
  GET  /v1/configuration/accounts/{id}/instruments/{instrument}/conditions
  GET  /v1/trading/accounts/{id}/snapshot
  POST /v1/trading/accounts/{id}/positions   (open; SL/TP accepted at open)
  DELETE /v1/trading/accounts/{id}/positions/{position_id}  (close)
  PATCH /v1/trading/accounts/{id}/orders/{order_id}  (modify order;
        SL/TP live in one attached "sltp" order object, so patching
        that order moves the stop server-side -- verified live on
        demo 2026-12-14; body must carry BOTH stop_loss_price and
        take_profit_price as 3dp strings)
  GET  /v1/trading/accounts/{id}/operations/{operation_id}
Mutating calls return a 202 ACK first; the final result comes via Server
Events or the operation-status read. Idempotency-Key is required
non-empty for mutations (persist before sending).
"""
import base64
import hashlib
import http.client
import json
import os
import stat
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent


def data_dir():
    """Persistent data dir, OUTSIDE the code dir so a Homedroid redeploy
    does not wipe state/logs. Override with the DATA_DIR env var.
    NOTE: Path('~/...') is NOT expanded by Path() -- expanduser() is
    required, and on Homedroid the phone Home is bind-mounted at
    /mnt/homedroid, which is the durable location, so prefer it when
    it exists."""
    env = os.environ.get("DATA_DIR", "").strip()
    if env:
        p = Path(os.path.expanduser(env))
    else:
        p = Path.home() / ".xau-demo-watcher"
    mount = Path("/mnt/homedroid/.xau-demo-watcher")
    if mount.exists() and p.name == ".xau-demo-watcher":
        return mount
    return p


# Homedroid: phone Home bind-mounted inside the deployment container.
HOMEDROID_CREDS_CANDIDATES = [
    Path("/mnt/homedroid/.xau-demo-watcher/.credentials_demo"),
    Path("/data/data/dev.homedroid/files/home/.xau-demo-watcher/.credentials_demo"),
]


def default_creds_path():
    env = os.environ.get("EXNESS_CREDENTIALS_FILE", "").strip()
    if env:
        return Path(os.path.expanduser(env))
    in_data = data_dir() / ".credentials_demo"
    if in_data.exists():
        return in_data
    for cand in HOMEDROID_CREDS_CANDIDATES:
        if cand.exists():
            return cand
    return HERE / ".credentials_demo"


CRED_PATH = HERE / ".credentials_demo"
EMPTY_BODY_HASH = "47DEQpj8HBSa-_TImW-5JCeuQeRkm5NMpJWZG3hSuFU"


def ap_cache_path():
    return data_dir() / "access_point.json"


def sanitize_key(key):
    """Trading write keys must be 5-128 chars in [A-Za-z0-9._~-]."""
    import re
    return re.sub(r"[^A-Za-z0-9._~-]", "-", str(key))


def b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def load_credentials(path=None):
    path = Path(path) if path else default_creds_path()
    if not path.exists():
        raise FileNotFoundError(f"credentials file missing: {path}")
    mode = stat.S_IMODE(os.stat(path).st_mode)
    if mode != 0o600:
        raise PermissionError(f"credentials file must be mode 600, is {oct(mode)}")
    with open(path) as f:
        creds = json.load(f)
    for k in ("api_key", "private_key", "account_id", "gateway"):
        if not creds.get(k):
            raise ValueError(f"credentials file missing {k}")
    if len(creds["private_key"]) != 128:
        raise ValueError("private_key should be 128 hex characters")
    return creds


def find_sltp_order(snapshot, position_id):
    """The attached SL/TP order object for a position, or None.

    Verified shape (demo, 2026-12-14): one order with
    order_type "sltp", position_id, stop_loss_price,
    take_profit_price, state "placed". The snapshot's orders list
    key is not relied on blindly: if "orders" is absent, scan the
    snapshot's list values for order-like dicts."""
    if not isinstance(snapshot, dict):
        return None
    lists = []
    if isinstance(snapshot.get("orders"), list):
        lists.append(snapshot["orders"])
    lists.extend(v for v in snapshot.values() if isinstance(v, list))
    for lst in lists:
        for o in lst:
            if (isinstance(o, dict)
                    and o.get("order_type") == "sltp"
                    and str(o.get("position_id")) == str(position_id)):
                return o
    return None


class ExnessClient:
    def __init__(self, creds=None):
        self.creds = creds or load_credentials()
        self.api_key = self.creds["api_key"]
        self.account_id = str(self.creds["account_id"])
        self.gateway = self.creds["gateway"].rstrip("/")
        self._access_point = None

    def _sign(self, method, path, body=b"", idempotency_key=""):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PrivateKey,
        )

        seed = bytes.fromhex(self.creds["private_key"])[:32]
        priv = Ed25519PrivateKey.from_private_bytes(seed)
        ts = int(time.time() * 1000)
        payload = {
            "api_key": self.api_key,
            "idempotency_key": idempotency_key,
            "timestamp": ts,
            "sign_version": 1,
            "method": method,
            "path": path,
            "body_hash": b64url(hashlib.sha256(body).digest()),
        }
        data = json.dumps(payload, separators=(",", ":")).encode()
        return {
            "EXN-API-KEY": self.api_key,
            "EXN-IDEMPOTENCY-KEY": idempotency_key,
            "EXN-TIMESTAMP": str(ts),
            "EXN-SIGN-VERSION": "1",
            "EXN-DATA": b64url(data),
            "EXN-SIGN": b64url(priv.sign(data)),
            "Content-Type": "application/json",
        }

    # Transport faults that mean "no usable reply arrived" (not a real
    # HTTP response). Retried below, for reads only.
    TRANSPORT_ERRORS = (http.client.IncompleteRead,
                        http.client.RemoteDisconnected,
                        TimeoutError, urllib.error.URLError)

    def _request(self, base, method, path, body=None, idempotency_key=""):
        raw = b"" if body is None else json.dumps(
            body, separators=(",", ":")).encode()
        # Reads are idempotent: retry up to 3 attempts (sleeps 5s, 10s).
        # Writes are NOT retried -- a truncated reply may mean the server
        # already acted, and re-sending risks a duplicate.
        attempts = 3 if method == "GET" else 1
        last_err = None
        for attempt in range(attempts):
            req = urllib.request.Request(
                base + path, data=raw if method in ("POST", "PATCH", "DELETE") and body is not None else None,
                headers=self._sign(method, path, raw, idempotency_key),
                method=method)
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    return r.status, json.loads(r.read().decode() or "{}")
            except urllib.error.HTTPError as e:
                try:
                    return e.code, json.loads(e.read().decode() or "{}")
                except ValueError:
                    return e.code, {"raw_error": "unparseable body"}
            except self.TRANSPORT_ERRORS as e:
                last_err = e
                if attempt < attempts - 1:
                    time.sleep(5 if attempt == 0 else 10)
        return 0, {"transport_error": str(last_err)}

    def access_point(self, force_rediscover=False):
        """Resolve once and cache: discovery is rate-limited (429 after a
        few calls). The cached Access Point is reused until a request to
        it returns 401/404, which means it changed."""
        if self._access_point and not force_rediscover:
            return self._access_point
        cache = ap_cache_path()
        if not force_rediscover and cache.exists():
            try:
                cached = json.loads(cache.read_text())
                if cached.get("access_point") and cached.get("account_id") == self.account_id:
                    self._access_point = cached["access_point"].rstrip("/")
                    return self._access_point
            except (ValueError, KeyError, OSError):
                pass
        path = f"/v1/trading/access-point?account_id={self.account_id}"
        status, body = self._request(self.gateway, "GET", path)
        if status != 200:
            raise RuntimeError(f"discovery failed {status}: {body}")
        self._access_point = body["access_point"].rstrip("/")
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps({
                "access_point": self._access_point,
                "account_id": self.account_id,
                "cached_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}))
        except OSError:
            pass
        return self._access_point

    def _request_ap(self, method, path, body=None, idempotency_key=""):
        """Request against the Access Point; on 401/404 the cached Access
        Point may have changed, so re-discover once and retry."""
        status, res = self._request(self.access_point(), method, path,
                                    body=body, idempotency_key=idempotency_key)
        if status in (401, 404):
            try:
                ap_cache_path().unlink(missing_ok=True)
            except OSError:
                pass
            self._access_point = None
            status, res = self._request(self.access_point(force_rediscover=True),
                                        method, path, body=body,
                                        idempotency_key=idempotency_key)
        return status, res

    def get_account(self):
        path = f"/v1/configuration/accounts/{self.account_id}/account"
        return self._request_ap("GET", path)

    def get_instruments(self):
        path = f"/v1/configuration/accounts/{self.account_id}/instruments"
        return self._request_ap("GET", path)

    def get_instrument_condition(self, instrument):
        path = (f"/v1/configuration/accounts/{self.account_id}"
                f"/instruments/{instrument}/conditions")
        return self._request_ap("GET", path)

    def get_candles(self, instrument, timeframe="M15", price_type="bid",
                    count=100, from_dt=None, to_dt=None):
        """Historical candles from the broker's own feed.
        `from` is required; give `to` or `count`. Account-scoped, so it
        goes to the Access Point like the other account calls."""
        import urllib.parse
        q = {"instrument": instrument, "price_type": price_type,
             "timeframe": timeframe}
        if from_dt:
            q["from"] = from_dt
        if to_dt:
            q["to"] = to_dt
        if count:
            q["count"] = str(count)
        query = urllib.parse.urlencode(q)
        path = (f"/v1/market-data/accounts/{self.account_id}/candles?{query}")
        return self._request_ap("GET", path)

    def get_snapshot(self):
        path = f"/v1/trading/accounts/{self.account_id}/snapshot"
        return self._request_ap("GET", path)

    def get_operation(self, operation_id):
        path = (f"/v1/trading/accounts/{self.account_id}"
                f"/operations/{operation_id}")
        return self._request_ap("GET", path)

    def open_position(self, instrument, side, volume,
                      stop_loss_price=None, take_profit_price=None,
                      comment=None, idempotency_key=None):
        """Market open. Returns (status, ack). ACK (202) means accepted,
        NOT filled -- confirm via operation status / snapshot."""
        if idempotency_key is None:
            idempotency_key = f"open-{int(time.time() * 1000)}"
        idempotency_key = sanitize_key(idempotency_key)
        body = {"instrument": instrument, "side": side,
                "volume": str(volume)}
        if stop_loss_price is not None:
            body["stop_loss_price"] = str(stop_loss_price)
        if take_profit_price is not None:
            body["take_profit_price"] = str(take_profit_price)
        if comment:
            body["comment"] = comment
        path = f"/v1/trading/accounts/{self.account_id}/positions"
        return self._request_ap("POST", path,
                                body=body, idempotency_key=idempotency_key)

    def close_position(self, position_id, idempotency_key=None):
        if idempotency_key is None:
            idempotency_key = f"close-{int(time.time() * 1000)}"
        idempotency_key = sanitize_key(idempotency_key)
        path = (f"/v1/trading/accounts/{self.account_id}"
                f"/positions/{position_id}")
        return self._request_ap("DELETE", path,
                                idempotency_key=idempotency_key)

    def modify_sltp(self, position_id, new_stop_loss_price,
                    new_take_profit_price, idempotency_key=None):
        """Move BOTH stop loss and take profit server-side by
        PATCH-ing the attached "sltp" order (verified live on demo
        2026-12-14; body carries both prices as 3dp strings).

        Used for fill-relative SL/TP after slippage (2026-12-15):
        planned distances are re-anchored to the actual fill price.
        Returns {ok, order_id, old_stop, new_stop, old_take_profit,
        take_profit_price, already, status, ack, error}. "already"
        means both prices were already at the requested values and
        no PATCH was sent (idempotent). No blind retry."""
        result = {"ok": False, "order_id": None, "old_stop": None,
                  "new_stop": float(new_stop_loss_price),
                  "old_take_profit": None,
                  "take_profit_price": float(new_take_profit_price),
                  "already": False, "status": None, "ack": None,
                  "error": None}
        status, snap = self.get_snapshot()
        if status != 200:
            result["error"] = f"snapshot_failed_{status}"
            result["status"] = status
            result["ack"] = snap
            return result
        sltp = find_sltp_order(snap, position_id)
        if sltp is None:
            result["error"] = "sltp_order_not_found"
            return result
        result["order_id"] = sltp.get("order_id")
        try:
            result["old_stop"] = float(sltp["stop_loss_price"])
            result["old_take_profit"] = float(sltp["take_profit_price"])
        except (KeyError, TypeError, ValueError):
            result["error"] = "sltp_prices_unparseable"
            return result
        if (abs(result["old_stop"] - result["new_stop"]) <= 0.001
                and abs(result["old_take_profit"]
                        - result["take_profit_price"]) <= 0.001):
            result["ok"] = True
            result["already"] = True
            return result
        if idempotency_key is None:
            idempotency_key = f"modify-sltp-{position_id}-{int(time.time() * 1000)}"
        idempotency_key = sanitize_key(idempotency_key)
        body = {"stop_loss_price": f"{result['new_stop']:.3f}",
                "take_profit_price": f"{result['take_profit_price']:.3f}"}
        path = (f"/v1/trading/accounts/{self.account_id}"
                f"/orders/{result['order_id']}")
        status, ack = self._request_ap("PATCH", path, body=body,
                                       idempotency_key=idempotency_key)
        result["status"] = status
        result["ack"] = ack
        if status in (200, 202):
            result["ok"] = True
        else:
            result["error"] = f"patch_failed_{status}"
        return result

    def modify_stop_loss(self, position_id, new_stop_loss_price,
                         take_profit_price=None, idempotency_key=None):
        """Move an open position's stop loss server-side.

        There is no PATCH-position endpoint; SL/TP live in one
        attached "sltp" order object and PATCH-ing that order moves
        the stop (verified live on demo 2026-12-14). The body must
        carry BOTH prices as 3dp strings (stop-only body untested):
        when take_profit_price is None the TP already on the sltp
        order is preserved exactly.

        Returns a dict: {ok, order_id, old_stop, new_stop,
        take_profit_price, already, status, ack, error}. "already"
        means the stop was already at the requested price and no
        PATCH was sent (idempotent). No blind retry: a failed PATCH
        returns ok=False and the caller decides (a deterministic
        idempotency key makes a later caller retry safe)."""
        result = {"ok": False, "order_id": None, "old_stop": None,
                  "new_stop": float(new_stop_loss_price),
                  "take_profit_price": None, "already": False,
                  "status": None, "ack": None, "error": None}
        status, snap = self.get_snapshot()
        if status != 200:
            result["error"] = f"snapshot_failed_{status}"
            result["status"] = status
            result["ack"] = snap
            return result
        sltp = find_sltp_order(snap, position_id)
        if sltp is None:
            result["error"] = "sltp_order_not_found"
            return result
        result["order_id"] = sltp.get("order_id")
        try:
            result["old_stop"] = float(sltp["stop_loss_price"])
            tp = (float(take_profit_price) if take_profit_price is not None
                  else float(sltp["take_profit_price"]))
        except (KeyError, TypeError, ValueError):
            result["error"] = "sltp_prices_unparseable"
            return result
        result["take_profit_price"] = tp
        if abs(result["old_stop"] - result["new_stop"]) <= 0.001:
            result["ok"] = True
            result["already"] = True
            return result
        if idempotency_key is None:
            idempotency_key = f"modify-stop-{position_id}-{int(time.time() * 1000)}"
        idempotency_key = sanitize_key(idempotency_key)
        body = {"stop_loss_price": f"{result['new_stop']:.3f}",
                "take_profit_price": f"{tp:.3f}"}
        path = (f"/v1/trading/accounts/{self.account_id}"
                f"/orders/{result['order_id']}")
        status, ack = self._request_ap("PATCH", path, body=body,
                                       idempotency_key=idempotency_key)
        result["status"] = status
        result["ack"] = ack
        if status in (200, 202):
            result["ok"] = True
        else:
            result["error"] = f"patch_failed_{status}"
        return result


if __name__ == "__main__":
    # Read-only smoke check: snapshot + instrument list (no trading).
    c = ExnessClient()
    s, snap = c.get_snapshot()
    print("snapshot:", s)
    print(json.dumps(snap, indent=2)[:2000])
    s, inst = c.get_instruments()
    print("instruments:", s)
    names = inst.get("instruments", inst) if isinstance(inst, dict) else inst
    gold = [n for n in (names if isinstance(names, list) else [])
            if "XAU" in str(n)]
    print("gold instruments:", gold)
