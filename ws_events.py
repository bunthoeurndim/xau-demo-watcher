#!/usr/bin/env python3
"""Exness Server Events WebSocket: instant demo TP/SL exit alerts.

Master B approved 2026-12-15: instead of noticing a server-side
TP/SL close only at the next 15-minute candle check, the daemon
holds a signed WebSocket to the demo account's Server Events
stream (``/v1/server-events/accounts/{id}/ws/events`` on the
account Access Point host), subscribes to ``transactions``, and
alerts within seconds when a tracked demo position closes
(multi-position since 2026-12-18: every tracked position is
matched by position_id, markers are per trade).

The phone image carries only ``cryptography`` (see
requirements.txt) -- no websocket-client -- so this module is a
minimal stdlib RFC 6455 client: TLS socket, HTTP upgrade with the
same Ed25519 signing headers as REST (empty idempotency key),
``exness-ws-protocol`` subprotocol, masked client frames,
fragmentation reassembly, ping->pong. No new dependencies.

DEMO ONLY: the listener refuses any account but the demo account
the trader guards on. Fail-open everywhere: a dead socket never
blocks the 15-minute loop or trading; the candle check remains
the backup exit path. Dedupe: a successful instant alert records
per-trade ``demo_exit_notified_marks`` in the trader state file
(legacy single ``demo_exit_notified`` mirrored), and the watcher
suppresses its paper exit text/photo for that entry (the paper
exit is still logged). If the paper exit fires first, the trader
removes that position from ``open_positions`` and this listener
finds nothing tracked for it, so no duplicate instant alert is
sent either.
"""
import base64
import hashlib
import json
import os
import socket
import ssl
import struct
import threading
import time
from datetime import datetime
from pathlib import Path

import exness_watcher as watcher
from exness_client import ExnessClient, data_dir, load_credentials
from telegram import send_telegram

try:
    from zoneinfo import ZoneInfo
    PP = ZoneInfo("Asia/Phnom_Penh")
except Exception:  # pragma: no cover
    from datetime import timedelta, timezone
    PP = timezone(timedelta(hours=7))

DEMO_ACCOUNT_ID = "30000281018"
WS_SUBPROTOCOL = "exness-ws-protocol"
STRATEGY_PREFIX = {"prime": "🟢 PRIME · ", "asia": "🟡 ASIA · "}
# Shared with the daemon health endpoint (main.STATUS mirrors it).
WS_STATUS = {"ws_connected": False, "ws_last_event_at": None}


def _log(msg):
    print(f"{datetime.now(tz=PP).isoformat(timespec='seconds')} {msg}",
          flush=True)


# ---------------------------------------------------------------------------
# Minimal RFC 6455 client (stdlib only)
# ---------------------------------------------------------------------------

def encode_frame(payload, opcode=0x1, mask_key=None):
    """One masked client frame (clients MUST mask)."""
    if isinstance(payload, str):
        payload = payload.encode()
    mask_key = mask_key or os.urandom(4)
    header = bytearray([0x80 | opcode])
    n = len(payload)
    if n < 126:
        header.append(0x80 | n)
    elif n < 65536:
        header.append(0x80 | 126)
        header += struct.pack(">H", n)
    else:
        header.append(0x80 | 127)
        header += struct.pack(">Q", n)
    masked = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    return bytes(header) + mask_key + masked


class FrameDecoder:
    """Incremental server-frame decoder. feed() returns a list of
    (opcode, payload) for complete messages; fragmented messages
    are reassembled, control frames pass through immediately."""

    def __init__(self):
        self.buf = bytearray()
        self._frag_opcode = None
        self._frag_parts = []

    def feed(self, data):
        self.buf += data
        out = []
        while True:
            frame = self._next_frame()
            if frame is None:
                return out
            fin, opcode, payload = frame
            if opcode in (0x8, 0x9, 0xA):  # close/ping/pong
                out.append((opcode, payload))
            elif opcode == 0x0:  # continuation
                self._frag_parts.append(payload)
                if fin:
                    out.append((self._frag_opcode,
                                b"".join(self._frag_parts)))
                    self._frag_opcode, self._frag_parts = None, []
            elif fin:
                out.append((opcode, payload))
            else:
                self._frag_opcode = opcode
                self._frag_parts = [payload]

    def _next_frame(self):
        buf = self.buf
        if len(buf) < 2:
            return None
        fin = bool(buf[0] & 0x80)
        opcode = buf[0] & 0x0F
        masked = bool(buf[1] & 0x80)
        length = buf[1] & 0x7F
        pos = 2
        if length == 126:
            if len(buf) < pos + 2:
                return None
            length = struct.unpack(">H", buf[pos:pos + 2])[0]
            pos += 2
        elif length == 127:
            if len(buf) < pos + 8:
                return None
            length = struct.unpack(">Q", buf[pos:pos + 8])[0]
            pos += 8
        mask = None
        if masked:
            if len(buf) < pos + 4:
                return None
            mask = bytes(buf[pos:pos + 4])
            pos += 4
        if len(buf) < pos + length:
            return None
        payload = bytes(buf[pos:pos + length])
        del buf[:pos + length]
        if mask:
            payload = bytes(b ^ mask[i % 4]
                            for i, b in enumerate(payload))
        return fin, opcode, payload


class WSConnection:
    """One TLS WebSocket connection to the Access Point host."""

    def __init__(self, client, timeout=20):
        self.client = client
        self.timeout = timeout
        self.sock = None
        self.decoder = FrameDecoder()
        self._pending = []

    def connect(self):
        ap = self.client.access_point()
        host = ap.replace("https://", "").replace("http://", "")
        host = host.rstrip("/").split("/")[0]
        path = (f"/v1/server-events/accounts/"
                f"{self.client.account_id}/ws/events")
        headers = self.client._sign("GET", path, b"", "")
        key = base64.b64encode(os.urandom(16)).decode()
        lines = [
            f"GET {path} HTTP/1.1",
            f"Host: {host}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {key}",
            "Sec-WebSocket-Version: 13",
            f"Sec-WebSocket-Protocol: {WS_SUBPROTOCOL}",
            "User-Agent: xau-demo-watcher/1.1.9",
        ]
        for k, v in headers.items():
            if k.lower() != "content-type":
                lines.append(f"{k}: {v}")
        raw = socket.create_connection((host, 443), timeout=self.timeout)
        ctx = ssl.create_default_context()
        self.sock = ctx.wrap_socket(raw, server_hostname=host)
        self.sock.settimeout(self.timeout)
        self.sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("WS handshake: connection closed")
            resp += chunk
            if len(resp) > 65536:
                raise ConnectionError("WS handshake: oversized reply")
        head, _, rest = resp.partition(b"\r\n\r\n")
        status = head.split(b"\r\n", 1)[0].decode(errors="replace")
        if " 101" not in status:
            raise ConnectionError(f"WS handshake refused: {status}")
        expect = base64.b64encode(hashlib.sha1(
            (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()
        ).digest()).decode()
        if expect.encode() not in head:
            raise ConnectionError("WS handshake: bad accept key")
        if rest:
            self._pending.extend(self.decoder.feed(rest))
        return self

    def send_text(self, text):
        self.sock.sendall(encode_frame(text, opcode=0x1))

    def subscribe_transactions(self):
        self.send_text(json.dumps(
            {"id": "transactions-1",
             "subscribe": {"event": "transactions"}}))

    def recv_message(self, timeout=30):
        """Next text message as str, or None on timeout. Raises on
        close/socket error so the caller reconnects."""
        self.sock.settimeout(timeout)
        while True:
            while self._pending:
                opcode, payload = self._pending.pop(0)
                if opcode == 0x9:  # ping -> pong, same payload
                    self.sock.sendall(encode_frame(payload, opcode=0xA))
                elif opcode == 0x8:
                    raise ConnectionError("WS closed by server")
                elif opcode in (0x1, 0x2):
                    return payload.decode(errors="replace")
            try:
                data = self.sock.recv(65536)
            except socket.timeout:
                return None
            if not data:
                raise ConnectionError("WS connection dropped")
            self._pending.extend(self.decoder.feed(data))

    def close(self):
        try:
            if self.sock:
                self.sock.sendall(encode_frame(b"", opcode=0x8))
        except Exception:
            pass
        try:
            if self.sock:
                self.sock.close()
        except Exception:
            pass
        self.sock = None


# ---------------------------------------------------------------------------
# Event interpretation (flexible: exact entity field names vary)
# ---------------------------------------------------------------------------

def _walk(obj):
    """Yield every dict nested in obj."""
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _walk(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk(v)


def _num(value):
    try:
        if isinstance(value, dict):
            value = value.get("amount", value.get("value"))
        return float(value)
    except (TypeError, ValueError):
        return None


def event_kind(payload):
    if not isinstance(payload, dict):
        return None
    for key in ("event_type", "event", "type", "name"):
        v = payload.get(key)
        if isinstance(v, str) and v:
            return v
    return None


def snapshot_position_ids(payload):
    """Position ids present in a trading_state_snapshot, or None
    when the payload carries no positions list at all."""
    ids = None
    for d in _walk(payload):
        positions = d.get("positions")
        if isinstance(positions, list):
            ids = {str(p.get("position_id") or p.get("id"))
                   for p in positions if isinstance(p, dict)}
    return ids


def close_info(payload, position_id):
    """If this transaction_event closes `position_id`, return
    {"close_price": float|None, "profit": float|None}; else None.

    A close is recognised by any of: a position entity for the id
    in a closed/final state or with zero volume, or a deal entity
    for the id whose type/entry marks it as closing (out/close)
    or that carries a close price. Opening deals (in/open) and
    unrelated ids never match. Balance deals never match."""
    pid = str(position_id)
    found = None
    for d in _walk(payload):
        ent_pid = d.get("position_id")
        if ent_pid is None and ("open_price" in d or "volume" in d):
            ent_pid = d.get("id")
        if ent_pid is None or str(ent_pid) != pid:
            continue
        state = str(d.get("state") or d.get("status") or "").lower()
        volume = _num(d.get("volume"))
        deal_type = str(d.get("type") or "").lower()
        entry = str(d.get("entry") or d.get("entry_type")
                    or "").lower()
        if deal_type in ("balance", "swap_fee", "admin_fee",
                         "dividend", "exness_dollar",
                         "null_compensation"):
            continue
        is_position = "open_price" in d or "side" in d
        closed = (
            state in ("closed", "close", "final", "filled_closed")
            or (is_position and volume == 0)
            or entry in ("out", "close", "closing", "out_by")
            or deal_type in ("close", "closing", "out")
            or "close_price" in d
            or "closed_at" in d or "close_time" in d)
        if not closed:
            continue
        price = None
        for k in ("close_price", "closing_price", "price",
                  "execution_price", "fill_price"):
            price = _num(d.get(k))
            if price:
                break
        profit = None
        for k in ("profit", "realized_pnl", "pnl", "net_profit"):
            profit = _num(d.get(k))
            if profit is not None:
                break
        if found is None or (found["close_price"] is None and price):
            found = {"close_price": price, "profit": profit}
    return found


def infer_outcome(direction, close_price, stop, target, be_stop=None):
    """TP/SL/lock/api-close from where the close price landed."""
    if close_price is None:
        return "closed"
    levels = []
    if target is not None:
        levels.append(("target", target))
    if be_stop is not None:
        levels.append(("breakeven_lock", be_stop))
    if stop is not None:
        levels.append(("stop", stop))
    if not levels:
        return "closed"
    name, level = min(levels, key=lambda kv: abs(close_price - kv[1]))
    # Within $1.50 of a level counts as that level triggering
    # (slippage through a stop/target is normally far smaller).
    return name if abs(close_price - level) <= 1.5 else "closed"


# ---------------------------------------------------------------------------
# Instant exit alert + dedupe state
# ---------------------------------------------------------------------------

def trader_state_path():
    return data_dir() / "trader_state_demo.json"


def _load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def _save_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=2)
    os.replace(tmp, path)


def _append_auto_log(event):
    try:
        p = data_dir() / "auto_trades_demo.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a") as f:
            f.write(json.dumps(event) + "\n")
    except Exception:
        pass


def _tracked_positions(tstate):
    """Tracked demo positions list, migrating the legacy single
    open_position dict."""
    positions = tstate.get("open_positions")
    if not isinstance(positions, list):
        positions = []
    positions = [p for p in positions if isinstance(p, dict)
                 and p.get("position_id")]
    legacy = tstate.get("open_position")
    if isinstance(legacy, dict) and legacy.get("position_id") \
            and legacy not in positions:
        positions.append(legacy)
    return positions


def _notified_marks(tstate):
    marks = tstate.get("demo_exit_notified_marks")
    if not isinstance(marks, dict):
        marks = {}
    legacy = tstate.get("demo_exit_notified")
    if isinstance(legacy, dict) and legacy.get("entry_time"):
        marks.setdefault(
            f"{legacy.get('strategy', 'prime')}|"
            f"{legacy['entry_time']}", legacy)
    return marks


def demo_exit_notified(entry_time, strategy):
    """True when the WS instant alert already covered this entry
    (watcher uses this to suppress its duplicate paper exit)."""
    tstate = _load_json(trader_state_path(), {})
    return any(str(m.get("entry_time")) == str(entry_time)
               and str(m.get("strategy", "prime")) == str(strategy)
               for m in _notified_marks(tstate).values()
               if isinstance(m, dict))


def handle_close_event(payload, chat_id, now=None, send_fn=None,
                       photo_fn=None, state_path=None):
    """If payload closes any tracked demo position(s), send the
    instant exit alert + chart for each and record per-trade
    dedupe markers. Returns True when at least one alert was
    sent. Fail-open: any problem returns False and the
    15-minute path remains the backup."""
    now = now or datetime.now(tz=PP)
    send = send_fn or (lambda text: send_telegram(text,
                                                  chat_id=chat_id))
    photo = photo_fn or watcher.maybe_chart_photo
    try:
        path = Path(state_path) if state_path else trader_state_path()
        tstate = _load_json(path, {})
        positions = _tracked_positions(tstate)
        if not positions:
            return False
        kind = event_kind(payload)
        candidates = []  # (open_pos, info, via)
        if kind == "trading_state_snapshot":
            ids = snapshot_position_ids(payload)
            if ids is None:
                return False
            for open_pos in positions:
                if str(open_pos["position_id"]) not in ids:
                    candidates.append(
                        (open_pos,
                         {"close_price": None, "profit": None},
                         "snapshot_absent"))
        elif kind in (None, "transaction_event"):
            for open_pos in positions:
                info = close_info(payload, open_pos["position_id"])
                if info is not None:
                    candidates.append(
                        (open_pos, info, "transaction_event"))
        else:
            return False
        sent_any = False
        for open_pos, info, via in candidates:
            if _alert_one_close(open_pos, info, via, tstate, path,
                                now, send, photo, chat_id):
                sent_any = True
        return sent_any
    except Exception as e:
        _log(f"ws close handling failed (non-fatal): "
             f"{type(e).__name__}: {e}")
        return False


def _alert_one_close(open_pos, info, via, tstate, path, now,
                     send, photo, chat_id=None):
    """Instant exit alert for ONE tracked position. Returns True
    when sent (or already notified)."""
    try:
        strategy = str(open_pos.get("strategy", "prime"))
        entry_time = open_pos.get("entry_time")
        marks = _notified_marks(tstate)
        if any(str(m.get("entry_time")) == str(entry_time)
               and str(m.get("strategy", "prime")) == strategy
               for m in marks.values() if isinstance(m, dict)):
            return False  # already alerted for this entry

        # Paper trade levels (for outcome/R/chart); fall back to
        # the trader's planned levels when paper state moved on.
        paper = watcher.load_state()
        slot = paper.get("strategies", {}).get(strategy, {})
        active = next(
            (a for a in watcher.slot_actives(slot)
             if str(a.get("entry_time")) == str(entry_time)), None)
        direction = int(open_pos.get("dir")
                        or (active or {}).get("dir") or 1)
        side = open_pos.get("side") or (
            "LONG" if direction == 1 else "SHORT")
        fill = _num(open_pos.get("fill_price")) or _num(
            open_pos.get("paper_entry")) or _num(
            (active or {}).get("entry"))
        stop = _num((active or {}).get("stop")) or _num(
            open_pos.get("planned_stop"))
        target = _num((active or {}).get("target")) or _num(
            open_pos.get("planned_target"))
        be_stop = _num((active or {}).get("be_stop")) if (
            active and active.get("be_armed")) else None
        # Planned distances (paper entry -> stop/target); the
        # live SL/TP were re-anchored to the fill (v1.1.8), so
        # outcome/R must use fill-relative levels, not paper ones.
        paper_entry = _num(open_pos.get("paper_entry")) or _num(
            (active or {}).get("entry"))
        stop_dist = None
        if paper_entry and stop:
            stop_dist = abs(paper_entry - stop)
        if not stop_dist:
            stop_dist = _num((active or {}).get("stop_dist"))
        if fill and stop_dist:
            stop = fill - direction * stop_dist
        if fill and paper_entry and target:
            target = fill + direction * abs(target - paper_entry)
        lots = _num(open_pos.get("lots")) or _num(
            (active or {}).get("lots")) or 0.01
        close_price = info.get("close_price")
        outcome = infer_outcome(direction, close_price, stop,
                                target, be_stop)
        net_r = pnl = None
        if close_price is not None and fill and stop_dist:
            net_r = direction * (close_price - fill) / stop_dist
            pnl = info.get("profit")
            if pnl is None:
                pnl = round(net_r * lots * 100, 2)
        icon = {"target": "🎯", "stop": "🛑",
                "breakeven_lock": "🔒"}.get(outcome, "🏁")
        reason = {"target": "target hit (TP)",
                  "stop": "stop hit (SL)",
                  "breakeven_lock": "locked profit exit",
                  "closed": "position closed"}[outcome]
        prefix = STRATEGY_PREFIX.get(strategy, "")
        lines = [f"{prefix}{icon} EXIT — {side} closed (DEMO) ⚡ "
                 f"· entry {str(entry_time)[11:16]}",
                 f"Reason: {reason} — instant Exness update "
                 f"{now:%H:%M:%S}"]
        if close_price is not None:
            lines.append(f"Close price: ${close_price:,.2f} · "
                         f"fill was ${fill:,.2f}")
        if net_r is not None:
            lines.append(f"Result: {net_r:+.2f}R ({pnl:+,.2f}$) · "
                         f"{lots:g} lots")
        if not send("\n".join(lines)):
            return False
        # Dedupe marker BEFORE the photo: a photo failure must
        # never re-alert, and the watcher must see the marker
        # before its next 15-minute exit check.
        mark = {
            "entry_time": entry_time, "strategy": strategy,
            "position_id": str(open_pos["position_id"]),
            "outcome": outcome, "close_price": close_price,
            "at": now.isoformat(timespec="seconds"), "via": via}
        marks = _notified_marks(tstate)
        marks[f"{strategy}|{entry_time}"] = mark
        tstate["demo_exit_notified_marks"] = marks
        tstate["demo_exit_notified"] = mark  # legacy mirror
        _save_json(path, tstate)
        _append_auto_log({
            "action": "ws_exit_detected", "strategy": strategy,
            "position_id": str(open_pos["position_id"]),
            "entry_time": entry_time, "outcome": outcome,
            "close_price": close_price, "net_r": (
                round(net_r, 4) if net_r is not None else None),
            "via": via,
            "at": now.isoformat(timespec="seconds"),
            "mode": "live"})
        _log(f"ws_exit_detected {strategy} {side} {outcome} "
             f"close={close_price}")
        try:
            trade = dict(active) if active else {
                "dir": direction, "entry": fill, "stop": stop,
                "target": target, "lots": lots,
                "entry_time": entry_time}
            caption = (f"{prefix}📸 EXIT {side} · {outcome} "
                       f"{(net_r or 0):+.2f}R ⚡ instant · "
                       f"OANDA:XAUUSD 15m")
            photo(caption,
                  watcher.exit_drawings(trade, outcome,
                                        close_price or fill or 0,
                                        net_r or 0, lots),
                  chat_id, False, now)
        except Exception as e:
            _log(f"ws exit chart failed (non-fatal): "
                 f"{type(e).__name__}")
        return True
    except Exception as e:
        _log(f"ws close handling failed (non-fatal): "
             f"{type(e).__name__}: {e}")
        return False


# ---------------------------------------------------------------------------
# Listener loop
# ---------------------------------------------------------------------------

class EventsListener:
    """Daemon thread: hold the transactions subscription, alert
    on tracked-position closes, reconnect with backoff. Status is
    mirrored into WS_STATUS (and optionally a shared dict)."""

    def __init__(self, chat_id, status=None, connect_fn=None,
                 stop_event=None):
        self.chat_id = chat_id
        self.status = status if status is not None else WS_STATUS
        self.connect_fn = connect_fn
        self.stop = stop_event or threading.Event()
        self.thread = None

    def _set(self, **kw):
        self.status.update(kw)
        WS_STATUS.update(kw)

    def _connect(self):
        if self.connect_fn:
            return self.connect_fn()
        cfg = _load_json(Path(__file__).resolve().parent
                         / "config_demo.json", {})
        if str(cfg.get("account_id")) != DEMO_ACCOUNT_ID:
            raise RuntimeError("config account is not the demo "
                               "account; WS listener refused")
        import auto_trader as trader
        client = ExnessClient(
            creds=load_credentials(trader.default_creds_path()))
        if str(client.account_id) != DEMO_ACCOUNT_ID:
            raise RuntimeError("credentials account is not the "
                               "demo account; WS listener refused")
        conn = WSConnection(client).connect()
        conn.subscribe_transactions()
        return conn

    def run(self):
        backoff = 5
        while not self.stop.is_set():
            conn = None
            try:
                conn = self._connect()
                self._set(ws_connected=True)
                _log("ws_connected (transactions subscribed)")
                _append_auto_log({
                    "action": "ws_connected",
                    "at": datetime.now(tz=PP).isoformat(
                        timespec="seconds"), "mode": "live"})
                backoff = 5
                while not self.stop.is_set():
                    msg = conn.recv_message(timeout=30)
                    if msg is None:
                        continue
                    self._set(ws_last_event_at=datetime.now(
                        tz=PP).isoformat(timespec="seconds"))
                    try:
                        payload = json.loads(msg)
                    except ValueError:
                        continue
                    handle_close_event(payload, self.chat_id)
            except Exception as e:
                _log(f"ws_disconnected: {type(e).__name__}: {e}")
                _append_auto_log({
                    "action": "ws_disconnected",
                    "error": type(e).__name__,
                    "at": datetime.now(tz=PP).isoformat(
                        timespec="seconds"), "mode": "live"})
            finally:
                self._set(ws_connected=False)
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
            if self.stop.wait(timeout=backoff):
                break
            backoff = min(backoff * 2, 60)

    def start(self):
        self.thread = threading.Thread(
            target=self.run, name="exness-ws-events", daemon=True)
        self.thread.start()
        return self.thread
