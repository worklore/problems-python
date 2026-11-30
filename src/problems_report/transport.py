"""The wire format: HTTP POSTs to problems.dev, with the standard library only.

`deliver(payload, key)` sends one payload built by `Reporter.build_batch()`
or by the Reporter's feedback tool, and is the only function here that talks
to the network. A retryable failure (network error, 429, 5xx) raises `Retry`,
so a queue or a serverless retry can send the same payload again; event ids
and the feedback idempotency key make a resend count once. Any other 4xx is
permanent: the status is returned and the payload should be dropped.
"""
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid

from ._version import __version__

ENDPOINT = "https://api.problems.dev/v1/events"
SDK_VERSION = "0.0.5"  # the @problemsdev/sdk version whose wire format this follows
MAX_BATCH = 50
KEY_RX = re.compile(r"^pb_pub_[a-f0-9]{48}$")
USER_AGENT = f"problemsdev-report-python/{__version__} (wire format {SDK_VERSION})"


class Retry(Exception):
    """A retryable failure: network error, HTTP 429 or 5xx. Send the same
    payload again later."""

    def __init__(self, reason, status=None, retry_after=None):
        super().__init__(reason)
        self.status = status
        self.retry_after = retry_after


def opted_out():
    """True when PROBLEMS_REPORTING=off|false|0 or DO_NOT_TRACK=1|true|yes,
    the Node SDK's switches."""
    return bool(re.match(r"^(off|false|0)$", os.environ.get("PROBLEMS_REPORTING", ""), re.I)
                or re.match(r"^(1|true|yes)$", os.environ.get("DO_NOT_TRACK", ""), re.I))


def valid_key(key):
    return isinstance(key, str) and bool(KEY_RX.match(key))


def feedback_url(endpoint=ENDPOINT):
    # As the SDK's new URL("/v1/feedback", endpoint): same origin, fixed path.
    return urllib.parse.urljoin(endpoint, "/v1/feedback")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # The SDK posts feedback with redirect: "error". A 3xx is not followed; it
    # surfaces as an HTTPError and counts as a permanent failure.
    def redirect_request(self, *args, **kwargs):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _retry_after(headers):
    try:
        seconds = float((headers or {}).get("retry-after") or 0)
    except (TypeError, ValueError):
        return None
    return min(seconds, 60.0) if seconds > 0 else None


def post(url, body, headers, timeout=5.0):
    """POST `body` as JSON. Returns (status, parsed JSON body or None).
    Raises Retry for a network error, 429 or 5xx."""
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST", headers={
        "content-type": "application/json", "user-agent": USER_AGENT, **headers})
    reply_headers = None
    try:
        with _opener.open(req, timeout=timeout) as r:
            status, raw = r.status, r.read(16 * 1024)
    except urllib.error.HTTPError as e:
        status, reply_headers = e.code, e.headers
        try:
            raw = e.read(16 * 1024)
        except Exception:
            raw = b""
        finally:
            e.close()
    except Exception as e:
        raise Retry(f"network: {type(e).__name__}") from None
    if status == 429 or status >= 500:
        raise Retry(f"HTTP {status}", status, _retry_after(reply_headers))
    try:
        parsed = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        parsed = None
    return status, parsed


def deliver(payload, key, endpoint=ENDPOINT, timeout=5.0):
    """Send one payload to problems.dev.

    `payload` is {"kind": "events", "events": [...]} (from build_batch) or
    {"kind": "feedback", "id": <32 hex>, "feedback": {...}} (from the
    feedback tool). Returns the HTTP status (202 = accepted, another 4xx =
    permanent, drop it), or None when nothing was sent: opted out by the
    environment, no valid key, or an empty or malformed payload.
    Raises Retry for a retryable failure.
    """
    if opted_out() or not valid_key(key) or not isinstance(payload, dict):
        return None
    kind = payload.get("kind")
    if kind == "events":
        events = [e for e in (payload.get("events") or []) if isinstance(e, dict)][:MAX_BATCH]
        if not events:
            return None
        status, _ = post(endpoint, {"version": 1, "sdkVersion": SDK_VERSION, "events": events},
                         {"x-problems-key": key}, timeout)
        return status
    if kind == "feedback":
        status, _ = deliver_feedback(payload, key, endpoint, timeout)
        return status
    return None


def deliver_feedback(payload, key, endpoint=ENDPOINT, timeout=5.0):
    """Like deliver() for a feedback payload, but returns (status, body) so
    the caller can read the server's feedbackId or error. (None, None) when
    nothing was sent."""
    fb, fid = payload.get("feedback"), str(payload.get("id") or "")
    if opted_out() or not valid_key(key) or not isinstance(fb, dict) or not re.match(r"^[0-9a-f]{32}$", fid):
        return None, None
    return post(feedback_url(endpoint), fb,
                {"x-problems-key": key, "idempotency-key": str(uuid.UUID(hex=fid))}, timeout)
