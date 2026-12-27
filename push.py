# -*- coding: utf-8 -*-
"""Phone notifications (Web Push). The app works without this: if the library is not
installed or the network is blocked, sessions still save and nothing is sent."""
import base64
import json
import os
import sys
from urllib.parse import urlsplit

try:
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    from py_vapid import Vapid
    from pywebpush import WebPushException, webpush
except ImportError:
    webpush = None

KEY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vapid.pem")   # private, made on each machine
HOSTS = ("fcm.googleapis.com", ".push.apple.com", ".push.services.mozilla.com", ".notify.windows.com")


def _key():
    if not os.path.exists(KEY_FILE):
        v = Vapid()
        v.generate_keys()
        v.save_key(KEY_FILE)
    return Vapid.from_file(KEY_FILE)


def public_key():
    """What the browser needs to subscribe, or None when notifications are unavailable."""
    if not webpush:
        return None
    try:
        raw = _key().public_key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    except Exception:
        return None
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def valid_endpoint(url):
    """Only real push services: the server will call this address."""
    try:
        u = urlsplit(url or "")
        return u.scheme == "https" and u.port in (None, 443) and not u.username and len(url) < 1000 and any(
            u.hostname == h or (h[0] == "." and (u.hostname or "").endswith(h)) for h in HOSTS)
    except ValueError:
        return False


def _failed(why):
    print("push not sent:", why, file=sys.stderr, flush=True)    # server log; no phone address in it
    return "failed"


def send(sub, message, contact):
    """'ok', 'gone' (the phone unsubscribed: forget it) or 'failed'."""
    if not webpush:
        return "failed"
    try:
        webpush({"endpoint": sub["endpoint"], "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]}},
                json.dumps(message, ensure_ascii=False), vapid_private_key=_key(), vapid_claims={"sub": contact},
                ttl=12 * 3600, timeout=6, headers={"Urgency": "high"})
        return "ok"
    except WebPushException as e:
        code = e.response.status_code if e.response is not None else None
        if code in (404, 410):
            return "gone"
        return _failed(f"HTTP {code}")
    except Exception as e:
        return _failed(type(e).__name__)
