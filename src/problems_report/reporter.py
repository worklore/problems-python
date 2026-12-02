"""The Reporter: queues one event per MCP tool call and sends them in batches.

What leaves per tool call: a random event id, the time, the tool name (only
a name from `tools`, else "unknown"), success or error, and for an error its
text, masked for secrets and email addresses and cut to 500 characters, no
stack. Per send_feedback call: task, kind, impact, description and the tool
it is about, masked the same way. As in SDK 0.0.6, an event can also carry
the MCP client's name and version (never its title) and `test: true` for test
traffic. Never arguments, results, the caller's identity, token, IP or session.

Nothing here raises into the host or changes a tool's answer.
"""
import atexit
import functools
import inspect
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os

from . import feedback as fbk
from .mask import scrub
from .transport import (ENDPOINT, MAX_BATCH, Retry, deliver, deliver_feedback, opted_out,
                        valid_key)

MAX_MESSAGE = 500
MAX_PENDING = 1000
MAX_BYTES = 64 * 1024
MAX_ATTEMPTS = 3
UNKNOWN = "unknown"
# A caller marks its own call as a test: _meta {"problems.dev/test": true}.
TEST_META = "problems.dev/test"
# Sent with every request from MCP protocol revision 2026-07-28.
CLIENT_META = "io.modelcontextprotocol/clientInfo"


def _line(value, cap):
    return " ".join(value.split())[:cap] if isinstance(value, str) else ""


def agent_info(value):
    """A client's name and version cut to what problems.dev accepts (one bad
    field gets the whole batch refused). Takes a dict or an object with
    `name` and `version` (an MCP Implementation). Never its title, which can
    name a person. None when there is no name."""
    if value is None:
        return None
    get = value.get if isinstance(value, dict) else (lambda k: getattr(value, k, None))
    name, version = _line(get("name"), 100), _line(get("version"), 50)
    if not name:
        return None
    return {"name": name, "version": version} if version else {"name": name}


def _test_run():
    return os.environ.get("PROBLEMS_TEST", "").strip().lower() in ("1", "true", "yes")


@dataclass
class FlushResult:
    """What one flush() did. `retryable` is True when it stopped on a network
    error, 429 or 5xx; those events stay queued (up to 3 attempts each)."""
    sent: int = 0
    status: int | None = None
    retryable: bool = False
    retry_after: float | None = None
    pending: int = 0
    dropped: int = 0


def _get(obj, name):
    return obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)


def error_text(result):
    """The error text of an MCP tool result, or None when the call succeeded.

    Takes a CallToolResult (dict or object with isError/content) or a whole
    JSON-RPC response ({"result": ...} or {"error": ...}). Mirrors the SDK's
    mcpError: an isError result's text parts, joined."""
    try:
        if isinstance(result, dict) and "jsonrpc" in result:
            if result.get("error"):
                return str((result["error"] or {}).get("message") or "error")
            result = result.get("result")
        if _get(result, "isError") is not True:
            return None
        parts = [_get(c, "text") for c in (_get(result, "content") or [])
                 if _get(c, "type") == "text" and isinstance(_get(c, "text"), str)]
        return "\n".join(parts) or "Tool returned an error"
    except Exception:
        return None


def _now():
    now = datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def _error_message(error):
    if isinstance(error, BaseException):
        return f"{type(error).__name__}: {error}"
    return str(error)


class Reporter:
    """Reports MCP tool-call outcomes and agent feedback to problems.dev.

    key:          the public ingest key, pb_pub_ + 48 hex. Defaults to the
                  PROBLEMS_PUBLIC_KEY environment variable. A malformed key
                  passed here raises ValueError; no key at all turns
                  reporting off (unless `send` is given).
    tools:        the names of your tools. A name outside this set is sent
                  as "unknown", so a caller's typo or probe never leaves.
                  Pass None to send any name (masked, cut to 100 characters),
                  as the Node SDK does.
    product:      your product's name, as agents see it in send_feedback.
    error_detail: False counts errors without their text. The environment
                  variable PROBLEMS_ERROR_DETAIL=off does the same.
    send:         optional hand-off. A callable that takes a payload dict
                  and returns True when it was accepted (for example an
                  async Lambda invoke or a queue put). With it, this process
                  never talks to problems.dev and needs no key; the other
                  side calls problems_report.deliver(payload, key).
    before_send:  optional hook on the masked error text. Return new text,
                  or None to count the error without text.
    before_feedback: optional hook on the masked feedback dict. Return a
                  dict, or None to withhold it.
    is_test:      optional rule that marks a call as a test (a deploy check,
                  CI), as the SDK's isTest. It gets a dict with "surface",
                  "operation", and when known "client" and "user_agent", and
                  returns True for a test. Test calls are still sent, with
                  `test: true`: problems.dev keeps them out of problems and
                  counts them in the overview. PROBLEMS_TEST=1 marks every
                  call of the process, and a request's _meta
                  {"problems.dev/test": true} marks that call. An exception
                  in the rule drops the event.
    """

    def __init__(self, key=None, *, tools, product="this server", error_detail=True, enabled=True,
                 send=None, before_send=None, before_feedback=None, is_test=None, feedback_tool_name=fbk.TOOL_NAME,
                 privacy_hint=False, max_per_session=fbk.MAX_PER_SESSION, endpoint=ENDPOINT, timeout=5.0):
        if key is not None and not valid_key(key):
            raise ValueError("A problems.dev public key looks like pb_pub_ followed by 48 hex characters.")
        if key is None:
            env_key = os.environ.get("PROBLEMS_PUBLIC_KEY", "").strip()
            key = env_key if valid_key(env_key) else None
        self.key = key
        self.tools = None if tools is None else frozenset(t for t in tools if isinstance(t, str))
        self.product = fbk.line(product, 60) or "this server"
        self.error_detail = error_detail
        self.send = send
        self.before_send = before_send
        self.before_feedback = before_feedback
        self.is_test = is_test
        self.feedback_tool_name = fbk.line(feedback_tool_name, 64) or fbk.TOOL_NAME
        self.privacy_hint = privacy_hint
        self.max_per_session = max_per_session if isinstance(max_per_session, int) and max_per_session > 0 \
            else fbk.MAX_PER_SESSION
        self.endpoint = endpoint
        self.timeout = timeout
        self._on = bool(enabled)
        self._queue = []          # [event, attempts]
        self._dropped = 0
        self._sent_per_session = {}
        self._lock = threading.Lock()
        self._thread = None
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._next_attempt = 0.0

    # -------------------------------------------------------------- state

    @property
    def enabled(self):
        """True when events and feedback can be delivered: not turned off by
        `enabled=False`, PROBLEMS_REPORTING=off or DO_NOT_TRACK=1, and a key
        or a `send` hand-off is configured. Read on every call."""
        return self._on and not opted_out() and bool(self.key or self.send)

    @property
    def pending(self):
        with self._lock:
            return len(self._queue)

    @property
    def dropped(self):
        return self._dropped

    def _detail_on(self):
        return self.error_detail and os.environ.get("PROBLEMS_ERROR_DETAIL", "").lower() not in ("off", "0", "false")

    def operation(self, tool):
        """The name that is sent for `tool`."""
        if self.tools is None:
            return (scrub(tool)[:100].strip() if isinstance(tool, str) else "") or UNKNOWN
        return tool if isinstance(tool, str) and tool in self.tools else UNKNOWN

    # ------------------------------------------------------------- record

    def record(self, tool, ok, error=None, *, meta=None, client=None, user_agent=None, test=False):
        """Queue one tool-call outcome. `error` is the error text or the
        exception (only its type and message are used, never the stack).
        Calls to the feedback tool are not usage and are not recorded.

        Optional context, as the SDK reads it from the request: `meta` is the
        request's _meta dict (its "problems.dev/test" flag and its
        "io.modelcontextprotocol/clientInfo"), `client` the client's name and
        version (a dict or an MCP Implementation, for example the clientInfo
        from initialize), `user_agent` the HTTP User-Agent (only shown to
        `is_test`, never sent), `test=True` marks the call as a test.
        Never raises."""
        try:
            if not self.enabled or tool == self.feedback_tool_name:
                return
            op = self.operation(tool)
            meta = meta if isinstance(meta, dict) else {}
            who = agent_info(meta.get(CLIENT_META)) or agent_info(client)
            is_test = test is True or _test_run() or meta.get(TEST_META) is True
            if not is_test and self.is_test:
                call = {"surface": "mcp", "operation": op}
                if who:
                    call["client"] = dict(who)
                if isinstance(user_agent, str) and user_agent:
                    call["user_agent"] = user_agent[:500]
                is_test = self.is_test(call) is True
            event = {"id": str(uuid.uuid4()), "timestamp": _now(), "surface": "mcp",
                     "operation": op, "outcome": "success" if ok else "error"}
            if not ok and self._detail_on():
                # "unknown tool: <name>" would echo the caller's text back out.
                text = "unknown tool" if op == UNKNOWN and self.tools is not None else \
                    _error_message("Tool returned an error" if error is None else error)
                msg = scrub(text)
                if self.before_send:
                    msg = self.before_send(msg)
                    msg = None if msg is None else scrub(msg)
                if msg is not None:
                    event["error"] = {"message": msg[:MAX_MESSAGE].strip() or "Tool returned an error"}
            if is_test:
                event["test"] = True
            if who:
                event["client"] = who
            with self._lock:
                if len(self._queue) >= MAX_PENDING:
                    self._dropped += 1
                    return
                self._queue.append([event, 0])
                full = len(self._queue) >= MAX_BATCH
            if full and self._thread:
                self._wake.set()
        except Exception:
            pass  # a hook or host data that fails drops the event, never the call

    def record_result(self, tool, result, **context):
        """Queue the outcome of a finished call from its MCP result (or the
        whole JSON-RPC response): isError results count as errors. Takes the
        same optional context as record()."""
        err = error_text(result)
        self.record(tool, err is None, err, **context)

    def track(self, name=None):
        """Decorator for a tool function, sync or async. An exception is
        recorded as an error and re-raised; a returned isError result is an
        error; anything else is a success.

            @reporter.track("search")
            def search(query: str) -> str: ...
        """
        if callable(name):
            return self.track()(name)

        def deco(fn):
            tool = name or fn.__name__
            if inspect.iscoroutinefunction(fn):
                @functools.wraps(fn)
                async def awrapper(*args, **kwargs):
                    try:
                        result = await fn(*args, **kwargs)
                    except Exception as e:
                        self.record(tool, False, e)
                        raise
                    self.record_result(tool, result)
                    return result
                return awrapper

            @functools.wraps(fn)
            def wrapper(*args, **kwargs):
                try:
                    result = fn(*args, **kwargs)
                except Exception as e:
                    self.record(tool, False, e)
                    raise
                self.record_result(tool, result)
                return result
            return wrapper
        return deco

    # -------------------------------------------------------------- batch

    def _take(self, max_events=MAX_BATCH):
        entries, size = [], 100
        with self._lock:
            while self._queue and len(entries) < min(max_events, MAX_BATCH):
                n = len(json.dumps(self._queue[0][0])) + 1
                if size + n > MAX_BYTES:
                    break
                entries.append(self._queue.pop(0))
                size += n
        return entries

    def build_batch(self, max_events=MAX_BATCH):
        """Take up to 50 queued events off the queue and return them as a
        payload, {"kind": "events", "events": [...]}, or None when nothing is
        queued. The payload is plain JSON: hand it to your own queue or
        serverless function, which sends it with deliver(payload, key)."""
        entries = self._take(max_events)
        return {"kind": "events", "events": [e for e, _ in entries]} if entries else None

    def _requeue(self, entries):
        again = []
        for entry in entries:
            entry[1] += 1
            if entry[1] >= MAX_ATTEMPTS:
                self._dropped += 1
            else:
                again.append(entry)
        with self._lock:
            self._queue[:0] = again
            if len(self._queue) > MAX_PENDING:
                self._dropped += len(self._queue) - MAX_PENDING
                del self._queue[MAX_PENDING:]

    def flush(self, timeout=None):
        """Send everything queued, now, in batches of up to 50. Returns a
        FlushResult. Stops at the first retryable failure (network, 429,
        5xx): those events stay queued and are tried at most 3 times. Other
        4xx drop the batch. With a `send` hand-off, a refused hand-off drops
        the batch (telemetry must not grow without bound). Never raises."""
        res = FlushResult()
        try:
            while True:
                entries = self._take()
                if not entries:
                    break
                payload = {"kind": "events", "events": [e for e, _ in entries]}
                if not self.enabled:
                    self._dropped += len(entries)
                    continue
                if self.send:
                    try:
                        ok = bool(self.send(payload))
                    except Exception:
                        ok = False
                    if ok:
                        res.sent += len(entries)
                    else:
                        self._dropped += len(entries)
                    continue
                try:
                    res.status = deliver(payload, self.key, self.endpoint, timeout or self.timeout)
                except Retry as r:
                    res.status, res.retryable = r.status, True
                    res.retry_after = r.retry_after or (10.0 if r.status == 429 else 2.0)
                    self._next_attempt = time.monotonic() + res.retry_after
                    self._requeue(entries)
                    break
                if res.status == 202:
                    res.sent += len(entries)
                else:
                    self._dropped += len(entries)
        except Exception:
            pass
        res.pending, res.dropped = self.pending, self._dropped
        return res

    # --------------------------------------------------- background flush

    def start(self, interval=2.0, flush_at_exit=True):
        """Flush from a daemon thread every `interval` seconds, or at once
        when 50 events are queued, and once more at interpreter exit. For
        long-running servers. Returns self."""
        if self._thread is None:
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, args=(interval,), name="problems-report",
                                            daemon=True)
            self._thread.start()
            if flush_at_exit:
                atexit.register(self.close)
        return self

    def _run(self, interval):
        while not self._stop.is_set():
            self._wake.wait(max(interval, self._next_attempt - time.monotonic()) if self.pending else interval)
            self._wake.clear()
            if self._stop.is_set():
                break
            if self.pending and time.monotonic() >= self._next_attempt:
                self.flush()

    def close(self, timeout=2.0):
        """Stop the background thread and send what is left, waiting at most
        about `timeout` seconds per request."""
        thread, self._thread = self._thread, None
        if thread:
            self._stop.set()
            self._wake.set()
            thread.join(timeout)
        return self.flush(timeout=timeout)

    # ----------------------------------------------------------- feedback

    def feedback_tool(self):
        """The send_feedback tool definition for tools/list."""
        return fbk.tool_definition(self.product, self.feedback_tool_name, self.privacy_hint)

    def instructions(self):
        """A sentence for your MCP server instructions (the SDK's
        feedbackInstructions)."""
        return (f"When a {self.product} tool is missing, broken or confusing, tell its maintainers with "
                f"{self.feedback_tool_name}, at most once per task, after you finish or give up.")

    def nudge(self):
        """The line to add to unexpected tool errors, pointing the agent to
        send_feedback; "" when feedback cannot be delivered."""
        if not self.enabled:
            return ""
        return f"If this error doesn't tell you how to fix the call, report it with {self.feedback_tool_name}."

    def _scrubbed(self, fb):
        fb = dict(fb, task=scrub(fb["task"])[:200], description=scrub(fb["description"])[:4096])
        if "operation" in fb:
            fb["operation"] = scrub(fb["operation"])[:100]
        return fb

    def send_feedback(self, args, surface="mcp"):
        """Check, mask and send one feedback item now. Returns
        {"status": "sent", "feedback_id": "fbk_..."} or {"status": "invalid" |
        "limited" | "disabled" | "failed", "message": <for the agent>}.
        Never raises."""
        try:
            if not self.enabled:
                return {"status": "disabled", "message": fbk.OFF}
            fb = fbk.normalize(args)
            if isinstance(fb, str):
                return {"status": "invalid", "message": fb}
            fb.setdefault("surface", surface)
            fb = self._scrubbed(fb)
            if self.before_feedback:
                changed = fbk.normalize(self.before_feedback(dict(fb)))
                if isinstance(changed, str):
                    return {"status": "disabled", "message": fbk.WITHHELD}
                fb = self._scrubbed(changed)
            fid = uuid.uuid4().hex  # one id for every attempt: a resend is stored once
            payload = {"kind": "feedback", "id": fid, "feedback": fb}
            if self.send:
                ok = bool(self.send(payload))
                return {"status": "sent", "feedback_id": "fbk_" + fid} if ok else \
                    {"status": "failed", "message": fbk.NOT_SENT}
            for _ in range(2):
                try:
                    status, body = deliver_feedback(payload, self.key, self.endpoint, self.timeout)
                except Retry as r:
                    if r.status == 429:
                        return {"status": "limited", "message": fbk.LIMITED}
                    continue  # network or 5xx: once more with the same id
                body = body if isinstance(body, dict) else {}
                if status == 202:
                    server_id = body.get("feedbackId")
                    return {"status": "sent",
                            "feedback_id": server_id if isinstance(server_id, str) else "fbk_" + fid}
                if status == 400:
                    err = body.get("error")
                    return {"status": "invalid",
                            "message": err[:500] if isinstance(err, str) else "Invalid feedback"}
                break
            return {"status": "failed", "message": fbk.NOT_SENT}
        except Exception:
            return {"status": "failed", "message": fbk.NOT_SENT}

    def handle_feedback(self, arguments, session=""):
        """The send_feedback tool handler: an MCP CallToolResult dict. At most
        `max_per_session` items per session id ("" is one shared bucket, as in
        the SDK when there is no session). Never raises."""
        def err(text):
            return {"content": [{"type": "text", "text": text}], "isError": True}
        try:
            session = str(session or "")
            with self._lock:
                used = self._sent_per_session.get(session, 0)
            if used >= self.max_per_session:
                return err(fbk.SESSION_USED)
            out = self.send_feedback(arguments)
            if out["status"] != "sent":
                return err(out["message"])
            with self._lock:
                if len(self._sent_per_session) >= fbk.MAX_SESSIONS and session not in self._sent_per_session:
                    self._sent_per_session.pop(next(iter(self._sent_per_session)))
                self._sent_per_session[session] = self._sent_per_session.get(session, 0) + 1
            data = {"feedback_id": out["feedback_id"]}
            return {"content": [{"type": "text", "text": json.dumps(data)}], "structuredContent": data}
        except Exception:
            return err(fbk.NOT_SENT)
