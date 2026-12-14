#!/usr/bin/env python3
"""Direct Telegram Bot API sender (no Muse, no surrogate).

Calls https://api.telegram.org/bot<token>/sendMessage with the bot token
from the TELEGRAM_BOT_TOKEN environment variable. The token value is
never printed or logged -- only the HTTP status is reported on failure.

Usage (env):
  TELEGRAM_BOT_TOKEN=<bot token> TELEGRAM_CHAT_ID=7989720061 \
      python3 telegram.py send --chat-id 7989720061 --text "hello"
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request
import uuid

BASE = "https://api.telegram.org"


def send_telegram(text, chat_id=None, dry_run=False):
    """Send one message. Returns True on success. In dry-run mode prints
    instead of sending. Returns False (no exception) when the token is
    missing or the API call fails, so the watcher keeps running."""
    if dry_run:
        print(f"[ALERT] {text}")
        return True
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = str(chat_id or os.environ.get("TELEGRAM_CHAT_ID", "7989720061"))
    if not token:
        print("telegram send failed: TELEGRAM_BOT_TOKEN is not set",
              file=sys.stderr)
        return False
    payload = json.dumps({"chat_id": chat, "text": text}).encode()
    req = urllib.request.Request(
        f"{BASE}/bot{token}/sendMessage", data=payload,
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            body = json.loads(r.read().decode() or "{}")
            if body.get("ok"):
                return True
            print(f"telegram send failed: HTTP {r.status} {body}",
                  file=sys.stderr)
            return False
    except urllib.error.HTTPError as e:
        print(f"telegram send failed: HTTP {e.code}", file=sys.stderr)
        return False
    except Exception as e:  # network error etc.
        print(f"telegram send failed: {type(e).__name__}", file=sys.stderr)
        return False


def send_telegram_photo(photo_bytes, caption, chat_id=None,
                        dry_run=False, timeout=15):
    """Send one photo (PNG bytes) with a caption via sendPhoto.
    Manual multipart/form-data, stdlib only. Returns True on
    success; False (no exception) when the token is missing or the
    API call fails. The token value is never printed or logged."""
    if dry_run:
        print(f"[PHOTO] {caption} ({len(photo_bytes)} bytes)")
        return True
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = str(chat_id or os.environ.get("TELEGRAM_CHAT_ID", "7989720061"))
    if not token:
        print("telegram photo failed: TELEGRAM_BOT_TOKEN is not set",
              file=sys.stderr)
        return False
    boundary = "----xau" + uuid.uuid4().hex
    parts = []
    for name, value in (("chat_id", chat), ("caption", caption)):
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n".encode())
    parts.append(
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="photo"; '
        'filename="chart.png"\r\n'
        "Content-Type: image/png\r\n\r\n".encode())
    body = b"".join(parts) + photo_bytes + \
        f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        f"{BASE}/bot{token}/sendPhoto", data=body,
        headers={"Content-Type":
                 f"multipart/form-data; boundary={boundary}"},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            resp = json.loads(r.read().decode() or "{}")
            if resp.get("ok"):
                return True
            print(f"telegram photo failed: HTTP {r.status}",
                  file=sys.stderr)
            return False
    except urllib.error.HTTPError as e:
        print(f"telegram photo failed: HTTP {e.code}", file=sys.stderr)
        return False
    except Exception as e:  # network error etc.
        print(f"telegram photo failed: {type(e).__name__}",
              file=sys.stderr)
        return False


def main(argv=None):
    ap = argparse.ArgumentParser(description="Send a Telegram message")
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("send")
    p.add_argument("--chat-id", default=None)
    p.add_argument("--text", required=True)
    args = ap.parse_args(argv)
    return 0 if send_telegram(args.text, args.chat_id) else 1


if __name__ == "__main__":
    sys.exit(main())
