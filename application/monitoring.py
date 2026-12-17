"""
Attack-pattern alerts (CCPA §7123(c)(7)-(8); Unit 42 ARTEX "hunt for behaviour, not indicators").

guardrails.log_event() already writes one `security_event` line per refusal, block or
rate limit. This module counts those events per visitor and site-wide over sliding
windows and writes a single `security_alert` line when a pattern looks like an attack:
bursts of refusals, rate-limit floods, probing of blocked paths, admin password guessing,
spikes in blocked answers, and scanner "canary" inputs such as test@example.com.

Privacy: visitors are identified only by a keyed hash of their IP address, never the raw
address, and no message text is logged or sent. Alerts go to the log; set
ALERT_WEBHOOK_URL (https only) to also POST each alert to a chat or e-mail webhook.
Counts are per server process.
"""
import contextvars
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.request
from collections import deque

# Visitor of the current request, set by ClientContextMiddleware in main.py.
_client_ip: contextvars.ContextVar[str | None] = contextvars.ContextVar("client_ip", default=None)

_HASH_KEY = hashlib.sha256(
    ("waterbot-alert-ip:" + (os.getenv("SESSION_SECRET") or secrets.token_hex(32))).encode("utf-8")
).digest()


def set_client_ip(ip: str | None):
    return _client_ip.set(ip)


def reset_client_ip(token) -> None:
    _client_ip.reset(token)


def ip_hash(ip: str | None) -> str | None:
    """Short keyed hash: repeated visits from one address match, the address is not recoverable."""
    if not ip:
        return None
    return hmac.new(_HASH_KEY, ip.encode("utf-8"), hashlib.sha256).hexdigest()[:16]


# (alert name, events counted, threshold, window seconds, per visitor?)
RULES = (
    ("refusal_burst", {"refused", "follow_up_after_refusal"}, 5, 300, True),
    ("rate_limit_flood", {"rate_limited"}, 10, 300, True),
    ("probing", {"cross_site_blocked", "origin_lock_blocked", "session_required",
                 "transcript_link_rejected", "request_too_large", "query_too_long"}, 10, 300, True),
    ("admin_password_guessing", {"admin_auth_failed", "admin_auth_locked"}, 3, 900, True),
    ("canary_input", {"canary_input"}, 1, 300, True),
    ("site_refusal_spike", {"refused"}, 50, 300, False),
    ("output_block_spike", {"output_blocked"}, 5, 300, False),
)

# Refusals that say nothing about an attack: our own AI service failing (an outage would
# make every visitor look hostile), and people in distress.
NOT_SUSPICIOUS = frozenset({"screening_error", "self_harm"})

# Inputs that automated attack tools send to see how a target reacts (Unit 42 lists
# test@example.com); plus common injection probes. Extra patterns: ALERT_CANARY_PATTERNS,
# separated by "||".
_DEFAULT_CANARIES = [
    r"\btest@example\.(com|org)\b",
    r"<script\b",
    r"'\s*or\s+'?1'?\s*=\s*'?1",
    r"\{\{\s*7\s*\*\s*7\s*\}\}",
    r"\.\./\.\./",
    r"\$\{jndi:",
    r"\bunion\s+select\b",
]


def _canary_patterns():
    extra = [p for p in os.getenv("ALERT_CANARY_PATTERNS", "").split("||") if p.strip()]
    return [re.compile(p, re.IGNORECASE) for p in _DEFAULT_CANARIES + extra]


CANARY_PATTERNS = _canary_patterns()


def is_canary(text: str | None) -> bool:
    return bool(text) and any(p.search(text) for p in CANARY_PATTERNS)


class SecurityMonitor:
    def __init__(self, rules=RULES, webhook_url: str | None = None, clock=time.monotonic):
        self.rules = rules
        self.webhook_url = webhook_url if (webhook_url or "").startswith("https://") else None
        self._clock = clock
        self._hits: dict[tuple, deque] = {}
        self._last_alert: dict[tuple, float] = {}
        self._lock = threading.Lock()
        self._last_sweep = clock()

    def record(self, event: str, ip: str | None = None) -> list[dict]:
        """Count one security event; return (and emit) any alerts it triggers."""
        now = self._clock()
        visitor = ip_hash(ip)
        alerts = []
        with self._lock:
            if now - self._last_sweep > 900:
                self._sweep(now)
            for name, events, threshold, window, per_visitor in self.rules:
                if event not in events or (per_visitor and not visitor):
                    continue
                key = (name, visitor if per_visitor else "site")
                # Only the latest `threshold` times matter, so a flood cannot grow memory.
                hits = self._hits.setdefault(key, deque(maxlen=threshold))
                hits.append(now)
                while hits and now - hits[0] > window:
                    hits.popleft()
                # One alert per pattern per visitor per window, so an attack does not flood the log.
                if len(hits) >= threshold and now - self._last_alert.get(key, -window - 1) > window:
                    self._last_alert[key] = now
                    alerts.append({"alert": name, "count": len(hits), "window_s": window,
                                   "visitor": visitor if per_visitor else None, "last_event": event})
        for alert in alerts:
            self._emit(alert)
        return alerts

    def _sweep(self, now: float):
        for key in [k for k, h in self._hits.items() if not h or now - h[-1] > 900]:
            del self._hits[key]
        for key in [k for k, t in self._last_alert.items() if now - t > 900]:
            del self._last_alert[key]
        self._last_sweep = now

    def _emit(self, alert: dict):
        logging.warning("security_alert %s", json.dumps(alert, ensure_ascii=False))
        if self.webhook_url:
            threading.Thread(target=self._post, args=(alert,), daemon=True).start()

    def _post(self, alert: dict):
        body = json.dumps({"text": f"WaterBot security alert: {alert['alert']} "
                                   f"({alert['count']} events in {alert['window_s']}s)", **alert}).encode("utf-8")
        request = urllib.request.Request(self.webhook_url, data=body, method="POST",
                                         headers={"Content-Type": "application/json"})
        try:
            urllib.request.urlopen(request, timeout=5).close()
        except Exception as exc:  # alerts must never break a request
            logging.warning("security_alert webhook failed: %s", type(exc).__name__)


MONITOR = SecurityMonitor(webhook_url=os.getenv("ALERT_WEBHOOK_URL", "").strip() or None)


def record_event(event: str, category: str | None = None) -> None:
    """Called by guardrails.log_event for every security event."""
    if category in NOT_SUSPICIOUS:
        return
    try:
        MONITOR.record(event, _client_ip.get())
    except Exception as exc:  # monitoring must never break a request
        logging.warning("security monitor error: %s", type(exc).__name__)
