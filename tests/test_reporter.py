"""Tool-call events: what is recorded, what leaves, batching, flushing and
the serverless hand-off."""
import asyncio
import json
import time
import unittest

from helpers import KEY, env, opener, requests
from problems_report import Reporter, error_text

TOOLS = {"search_stories", "get_story"}


def err_result(text):
    return {"content": [{"type": "text", "text": text}], "isError": True}


class HandOff:
    """A fake async invoke / queue put for the `send` hand-off."""
    def __init__(self, ok=True):
        self.payloads, self.ok = [], ok

    def __call__(self, payload):
        if self.ok is None:
            raise OSError("lambda down")
        self.payloads.append(json.loads(json.dumps(payload)))  # must be plain JSON
        return self.ok


class TestSwitches(unittest.TestCase):
    def test_off_without_a_key_records_nothing(self):
        with env():
            r = Reporter(tools=TOOLS)
            r.record("search_stories", True)
        self.assertFalse(r.enabled)
        self.assertEqual(r.pending, 0)

    def test_key_from_the_environment(self):
        with env(PROBLEMS_PUBLIC_KEY=KEY):
            self.assertTrue(Reporter(tools=TOOLS).enabled)
        with env(PROBLEMS_PUBLIC_KEY="pb_pub_short"):
            self.assertFalse(Reporter(tools=TOOLS).enabled)

    def test_a_malformed_key_passed_in_code_raises(self):
        with self.assertRaises(ValueError):
            Reporter("pb_pub_xyz", tools=TOOLS)

    def test_opt_out_wins_over_a_key(self):
        for extra in ({"PROBLEMS_REPORTING": "off"}, {"PROBLEMS_REPORTING": "FALSE"}, {"DO_NOT_TRACK": "1"},
                      {"DO_NOT_TRACK": "yes"}):
            with self.subTest(extra=extra), env(**extra):
                r = Reporter(KEY, tools=TOOLS)
                r.record("search_stories", True)
                self.assertEqual(r.pending, 0)
        with env():
            r = Reporter(KEY, tools=TOOLS, enabled=False)
            r.record("search_stories", True)
            self.assertEqual(r.pending, 0)


class TestEvents(unittest.TestCase):
    def setUp(self):
        self.env = env()
        self.env.start()
        self.addCleanup(self.env.stop)
        self.r = Reporter(KEY, tools=TOOLS)

    def event(self):
        (e,) = self.r.build_batch()["events"]
        return e

    def test_success_event_has_only_the_sdk_fields(self):
        self.r.record("search_stories", True)
        e = self.event()
        self.assertEqual(set(e), {"id", "timestamp", "surface", "operation", "outcome"})
        self.assertEqual((e["surface"], e["operation"], e["outcome"]), ("mcp", "search_stories", "success"))
        self.assertRegex(e["id"], r"^[0-9a-f-]{36}$")
        self.assertRegex(e["timestamp"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")

    def test_error_text_is_masked_cut_and_has_no_stack(self):
        self.r.record("get_story", False, "failed for jane@example.com, token=abcdefghijklmnop123 " + "x" * 900)
        e = self.event()
        self.assertEqual(e["outcome"], "error")
        self.assertEqual(set(e["error"]), {"message"})
        self.assertLessEqual(len(e["error"]["message"]), 500)
        self.assertNotIn("jane@example.com", e["error"]["message"])
        self.assertNotIn("abcdefghijklmnop123", e["error"]["message"])

    def test_an_exception_sends_its_type_and_message_only(self):
        try:
            raise KeyError("slug")
        except KeyError as exc:
            self.r.record("get_story", False, exc)
        self.assertEqual(self.event()["error"], {"message": "KeyError: 'slug'"})

    def test_unknown_tool_name_is_not_sent(self):
        self.r.record("jane_doe_private_tool", False, "unknown tool: jane_doe_private_tool")
        e = self.event()
        self.assertEqual(e["operation"], "unknown")
        self.assertNotIn("jane_doe", json.dumps(e))

    def test_tools_none_sends_any_name_masked(self):
        r = Reporter(KEY, tools=None)
        r.record("lookup_jane@example.com", True)
        (e,) = r.build_batch()["events"]
        self.assertEqual(e["operation"], "[REDACTED]")

    def test_error_detail_off_counts_without_text(self):
        for r, ctx in ((Reporter(KEY, tools=TOOLS, error_detail=False), env()),
                       (Reporter(KEY, tools=TOOLS), env(PROBLEMS_ERROR_DETAIL="off"))):
            with ctx:
                r.record("get_story", False, "boom")
            (e,) = r.build_batch()["events"]
            self.assertEqual(e["outcome"], "error")
            self.assertNotIn("error", e)

    def test_before_send_can_edit_or_withhold(self):
        r = Reporter(KEY, tools=TOOLS, before_send=lambda m: m.replace("acct-42", "acct"))
        r.record("get_story", False, "no access for acct-42")
        self.assertEqual(r.build_batch()["events"][0]["error"]["message"], "no access for acct")
        r = Reporter(KEY, tools=TOOLS, before_send=lambda m: None)
        r.record("get_story", False, "boom")
        self.assertNotIn("error", r.build_batch()["events"][0])

    def test_a_failing_hook_drops_the_event_and_never_raises(self):
        r = Reporter(KEY, tools=TOOLS, before_send=lambda m: 1 / 0)
        r.record("get_story", False, "boom")
        self.assertEqual(r.pending, 0)

    def test_feedback_calls_are_not_usage(self):
        self.r.record("send_feedback", True)
        self.assertEqual(self.r.pending, 0)

    def test_queue_is_bounded(self):
        for _ in range(1005):
            self.r.record("get_story", True)
        self.assertEqual((self.r.pending, self.r.dropped), (1000, 5))


class TestResults(unittest.TestCase):
    def setUp(self):
        self.env = env()
        self.env.start()
        self.addCleanup(self.env.stop)
        self.r = Reporter(KEY, tools=TOOLS)

    def test_error_text(self):
        self.assertIsNone(error_text({"content": [{"type": "text", "text": "ok"}]}))
        self.assertEqual(error_text(err_result("story not found")), "story not found")
        self.assertEqual(error_text({"isError": True, "content": []}), "Tool returned an error")
        self.assertEqual(error_text({"jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": "bad"}}), "bad")
        self.assertEqual(error_text({"jsonrpc": "2.0", "id": 1, "result": err_result("nope")}), "nope")
        self.assertIsNone(error_text("plain string result"))

    def test_record_result(self):
        self.r.record_result("get_story", err_result("story not found"))
        self.r.record_result("search_stories", {"content": []})
        events = self.r.build_batch()["events"]
        self.assertEqual([(e["operation"], e["outcome"]) for e in events],
                         [("get_story", "error"), ("search_stories", "success")])
        self.assertEqual(events[0]["error"]["message"], "story not found")

    def test_track_sync_and_async(self):
        @self.r.track("search_stories")
        def search(query):
            if not query:
                raise ValueError("query is empty")
            return "found"

        @self.r.track
        async def get_story(slug):
            return err_result("story not found")

        self.assertEqual(search("ci"), "found")
        with self.assertRaises(ValueError):
            search("")
        asyncio.run(get_story("x"))
        events = self.r.build_batch()["events"]
        self.assertEqual([(e["operation"], e["outcome"]) for e in events],
                         [("search_stories", "success"), ("search_stories", "error"), ("get_story", "error")])
        self.assertEqual(events[1]["error"]["message"], "ValueError: query is empty")
        self.assertEqual(search.__name__, "search")


class TestFlush(unittest.TestCase):
    def setUp(self):
        self.env = env()
        self.env.start()
        self.addCleanup(self.env.stop)
        self.r = Reporter(KEY, tools=TOOLS)

    def test_build_batch_takes_at_most_50(self):
        for _ in range(120):
            self.r.record("get_story", True)
        sizes = []
        while (p := self.r.build_batch()):
            self.assertEqual(p["kind"], "events")
            sizes.append(len(p["events"]))
        self.assertEqual(sizes, [50, 50, 20])
        self.assertIsNone(self.r.build_batch())

    def test_flush_sends_everything_in_batches(self):
        for _ in range(60):
            self.r.record("get_story", True)
        with opener(202) as op:
            res = self.r.flush()
        self.assertEqual((res.sent, res.status, res.retryable, res.pending), (60, 202, False, 0))
        self.assertEqual([len(json.loads(q.data)["events"]) for q in requests(op)], [50, 10])

    def test_flush_with_nothing_queued_sends_nothing(self):
        with opener(202) as op:
            res = self.r.flush()
        op.assert_not_called()
        self.assertEqual(res.sent, 0)

    def test_retryable_failure_keeps_events_for_three_attempts(self):
        self.r.record("get_story", True)
        for status in (503, 429, OSError("down")):
            with opener(status):
                res = self.r.flush()
            self.assertTrue(res.retryable)
        self.assertEqual((res.pending, res.dropped), (0, 1))  # third failure drops it

    def test_retry_resends_the_same_event_id(self):
        self.r.record("get_story", True)
        with opener(500, 202) as op:
            self.assertTrue(self.r.flush().retryable)
            self.assertEqual(self.r.flush().sent, 1)
        first, second = (json.loads(q.data)["events"][0]["id"] for q in requests(op))
        self.assertEqual(first, second)

    def test_other_4xx_drops_the_batch(self):
        self.r.record("get_story", True)
        with opener(400):
            res = self.r.flush()
        self.assertEqual((res.status, res.retryable, res.pending, res.dropped), (400, False, 0, 1))

    def test_background_thread_flushes_and_close_sends_the_rest(self):
        with opener(202) as op:
            self.r.start(interval=0.05, flush_at_exit=False)
            self.r.record("get_story", True)
            deadline = time.time() + 2
            while self.r.pending and time.time() < deadline:
                time.sleep(0.01)
            self.r.record("search_stories", True)
            res = self.r.close()
        sent = [e["operation"] for q in requests(op) for e in json.loads(q.data)["events"]]
        self.assertEqual(sorted(sent), ["get_story", "search_stories"])
        self.assertEqual(res.pending, 0)


class TestHandOff(unittest.TestCase):
    """The serverless pattern: the API process hands payloads to `send` and
    never talks to problems.dev; it needs no key."""

    def test_flush_hands_off_and_never_posts(self):
        lam = HandOff()
        with env(), opener(202) as op:
            r = Reporter(tools=TOOLS, send=lam)
            self.assertTrue(r.enabled)
            r.record("search_stories", True)
            r.record("get_story", False, "story not found")
            res = r.flush()
        op.assert_not_called()
        self.assertEqual(res.sent, 2)
        (p,) = lam.payloads
        self.assertEqual(p["kind"], "events")
        self.assertEqual([e["operation"] for e in p["events"]], ["search_stories", "get_story"])

    def test_a_refused_or_failing_hand_off_drops_and_never_raises(self):
        for ok in (False, None):
            with env():
                r = Reporter(tools=TOOLS, send=HandOff(ok))
                r.record("search_stories", True)
                res = r.flush()
            self.assertEqual((res.sent, res.pending, res.dropped), (0, 0, 1))

    def test_opt_out_wins_over_a_hand_off(self):
        lam = HandOff()
        with env(DO_NOT_TRACK="1"):
            r = Reporter(tools=TOOLS, send=lam)
            r.record("search_stories", True)
            r.flush()
        self.assertEqual(lam.payloads, [])


class TestLatency(unittest.TestCase):
    def test_record_adds_little(self):
        with env():
            r = Reporter(KEY, tools=TOOLS)
            t0 = time.perf_counter()
            for i in range(500):
                r.record("get_story", i % 2 == 0, "story not found")
                if r.pending >= 50:
                    r.build_batch()
            per_call = (time.perf_counter() - t0) / 500
        self.assertLess(per_call, 0.002)


if __name__ == "__main__":
    unittest.main()


class TestTestCallsAndClients(unittest.TestCase):
    """SDK 0.0.6: test calls are sent marked `test: true`, and the client's
    name and version go with each event when known."""

    def events(self, **kw):
        hand = HandOff()
        r = Reporter(tools=TOOLS, send=hand, **kw)
        return r, hand

    def sent(self, r, hand):
        r.flush()
        return [e for p in hand.payloads for e in p["events"]]

    def test_three_ways_to_mark_a_test_and_plain_calls_stay_plain(self):
        with env():
            r, hand = self.events(is_test=lambda c: (c.get("user_agent") or "").startswith("acme-deploy"))
            r.record("get_story", False, "no such story", meta={"problems.dev/test": True})
            r.record("get_story", False, "no such story", user_agent="acme-deploy/2.0")
            r.record("get_story", False, "no such story", test=True)
            r.record("get_story", False, "no such story", meta={"problems.dev/test": "yes"},
                     user_agent="Claude-User")
            events = self.sent(r, hand)
        self.assertEqual([e.get("test") for e in events], [True, True, True, None])

    def test_problems_test_env_marks_every_call(self):
        with env(PROBLEMS_TEST="1"):
            r, hand = self.events()
            r.record("search_stories", True)
            r.record_result("get_story", err_result("boom"))
            events = self.sent(r, hand)
        self.assertEqual([e.get("test") for e in events], [True, True])

    def test_is_test_sees_operation_client_and_user_agent_and_a_throw_drops(self):
        seen = []
        with env():
            r, hand = self.events(is_test=lambda c: seen.append(c) or False)
            r.record("search_stories", True, client={"name": "claude-code", "version": "2.1.0"},
                     user_agent="ua/1")
            self.assertEqual(seen, [{"surface": "mcp", "operation": "search_stories",
                                     "client": {"name": "claude-code", "version": "2.1.0"},
                                     "user_agent": "ua/1"}])

            def boom(call):
                raise RuntimeError("bad rule")
            r2, hand2 = self.events(is_test=boom)
            r2.record("search_stories", True)
            self.assertEqual(self.sent(r2, hand2), [])

    def test_client_info_is_sanitized_and_never_its_title(self):
        class Impl:  # an MCP Implementation object
            name, version, title = "codex", "0.9", "Jane's laptop"
        info = lambda v: {"io.modelcontextprotocol/clientInfo": v}
        with env():
            r, hand = self.events()
            r.record("search_stories", True, meta=info({"name": "  claude-code ", "version": "2.1.0",
                                                         "title": "Jane"}))
            r.record("search_stories", True, meta=info({"name": "x" * 150, "version": ""}))
            r.record("search_stories", True, meta=info({"name": "   "}))
            r.record("search_stories", True, client=Impl())
            r.record("search_stories", True, meta=info({"name": "from-meta"}), client={"name": "from-init"})
            r.record("search_stories", True)
            events = self.sent(r, hand)
        self.assertEqual([e.get("client") for e in events],
                         [{"name": "claude-code", "version": "2.1.0"}, {"name": "x" * 100}, None,
                          {"name": "codex", "version": "0.9"}, {"name": "from-meta"}, None])

    def test_wire_format_is_0_0_6(self):
        from problems_report import SDK_VERSION
        with env():
            r, hand = self.events()
            r.record("search_stories", True)
            r.flush()
        self.assertEqual(SDK_VERSION, "0.0.6")
        self.assertEqual(hand.payloads[0].get("sdkVersion", SDK_VERSION), "0.0.6")
