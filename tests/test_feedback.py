"""send_feedback: the SDK's tool definition, its checks and limits, masking,
the wire format and what the agent is told."""
import json
import re
import unittest
import urllib.error

from helpers import KEY, Resp, env, http_error, opener, requests
from problems_report import Reporter, feedback_tool_definition, normalize_feedback

GOOD = {"task": "Find a story about flaky CI", "kind": "confusing", "impact": "friction",
        "description": "search_stories returned nothing for 'ci retry' though a story exists.",
        "tool_name": "search_stories"}
SDK_DESCRIPTION = "\n".join([
    "Send feedback about the Acme tools to their maintainers, when a tool was missing, broken or confusing, "
    "or to suggest an improvement.",
    "",
    "<hints>",
    "- Use it at most once per task, after you finish or give up.",
    "- Skip it if the task went fine. Don't use it to log progress or to test it.",
    "- It goes to the Acme maintainers, not to the user's account.",
    "- Don't include secrets, credentials or personal data.",
    "</hints>",
    "",
    "<example>",
    'send_feedback(task="Find slow endpoints", kind="missing", impact="blocked", '
    'description="No tool returns p95 latency per endpoint, so I couldn\'t rank them.")',
    "</example>",
])


class HandOff:
    def __init__(self, ok=True):
        self.payloads, self.ok = [], ok

    def __call__(self, payload):
        self.payloads.append(json.loads(json.dumps(payload)))
        return self.ok


class TestToolDefinition(unittest.TestCase):
    def test_matches_the_sdk(self):
        t = feedback_tool_definition("Acme")
        self.assertEqual(t["name"], "send_feedback")
        self.assertEqual(t["title"], "Send feedback to the Acme team")
        self.assertEqual(t["description"], SDK_DESCRIPTION)
        s = t["inputSchema"]
        self.assertEqual(s["required"], ["task", "kind", "impact", "description"])
        self.assertEqual(set(s["properties"]), {"task", "kind", "impact", "description", "tool_name"})
        self.assertEqual((s["properties"]["task"]["minLength"], s["properties"]["task"]["maxLength"]), (1, 200))
        self.assertEqual((s["properties"]["description"]["minLength"], s["properties"]["description"]["maxLength"]),
                         (10, 4096))
        self.assertEqual(s["properties"]["kind"]["enum"], ["missing", "broken", "confusing", "idea"])
        self.assertEqual(s["properties"]["impact"]["enum"], ["blocked", "worked_around", "friction"])
        self.assertEqual(s["properties"]["tool_name"]["description"], "The Acme tool this is about, if any.")
        self.assertEqual(t["annotations"], {"title": "Send feedback to the Acme team", "readOnlyHint": False,
                                            "destructiveHint": False, "idempotentHint": False,
                                            "openWorldHint": True})

    def test_privacy_hint_is_opt_in(self):
        self.assertNotIn("problems.dev", feedback_tool_definition("Acme")["description"])
        d = feedback_tool_definition("Acme", privacy_hint=True)["description"]
        self.assertIn("problems.dev", d)
        self.assertIn("masked", d)

    def test_custom_name_and_instructions(self):
        r = Reporter(KEY, tools=[], product="Acme", feedback_tool_name="acme_feedback")
        self.assertEqual(r.feedback_tool()["name"], "acme_feedback")
        self.assertIn('acme_feedback(task="Find slow endpoints"', r.feedback_tool()["description"])
        self.assertEqual(r.instructions(), "When a Acme tool is missing, broken or confusing, tell its maintainers "
                                           "with acme_feedback, at most once per task, after you finish or give up.")


class TestNormalize(unittest.TestCase):
    def test_invalid_feedback_says_what_to_fix(self):
        for bad, part in ((dict(GOOD, description="TODO......."), "say what you tried"),
                          (dict(GOOD, description="short"), "10 to 4,096"),
                          (dict(GOOD, kind="angry"), "kind: one of"),
                          (dict(GOOD, impact="meh"), "impact: one of"),
                          (dict(GOOD, task="   "), "task: a short phrase"),
                          (dict(GOOD, task="x" * 201), "task: a short phrase"),
                          ({}, "task:")):
            with self.subTest(bad=bad):
                msg = normalize_feedback(bad)
                self.assertIsInstance(msg, str)
                self.assertTrue(msg.startswith("Invalid feedback: "))
                self.assertIn(part, msg)
        self.assertEqual(normalize_feedback("nope"), "Invalid feedback")

    def test_tool_name_aliases_and_one_line(self):
        for k in ("operation", "toolName", "tool_name"):
            args = {kk: v for kk, v in GOOD.items() if kk != "tool_name"}
            args[k] = "  search\n stories "
            self.assertEqual(normalize_feedback(args)["operation"], "search stories")


class TestSendFeedback(unittest.TestCase):
    def setUp(self):
        self.env = env()
        self.env.start()
        self.addCleanup(self.env.stop)
        self.r = Reporter(KEY, tools={"search_stories"}, product="Acme")

    def test_posts_masked_feedback_with_a_retry_safe_id(self):
        args = dict(GOOD, description="It failed for jane@example.com, token=abcdefghijklmnop123")
        with opener(Resp(202, {"feedbackId": "fbk_" + "f" * 32})) as op:
            res = self.r.handle_feedback(args, session="s1")
        self.assertNotIn("isError", res)
        self.assertEqual(res["structuredContent"], {"feedback_id": "fbk_" + "f" * 32})
        self.assertEqual(json.loads(res["content"][0]["text"]), res["structuredContent"])
        (req,) = requests(op)
        self.assertEqual(req.full_url, "https://api.problems.dev/v1/feedback")
        self.assertEqual(req.get_header("X-problems-key"), KEY)
        self.assertRegex(req.get_header("Idempotency-key"), r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-")
        fb = json.loads(req.data)
        self.assertEqual((fb["kind"], fb["impact"], fb["operation"], fb["surface"]),
                         ("confusing", "friction", "search_stories", "mcp"))
        self.assertNotIn("jane@example.com", fb["description"])
        self.assertNotIn("abcdefghijklmnop123", fb["description"])
        self.assertEqual(set(fb), {"task", "kind", "impact", "description", "operation", "surface"})

    def test_falls_back_to_its_own_id(self):
        with opener(202) as op:
            res = self.r.send_feedback(GOOD)
        key = requests(op)[0].get_header("Idempotency-key")
        self.assertEqual(res, {"status": "sent", "feedback_id": "fbk_" + key.replace("-", "")})

    def test_a_network_failure_is_retried_once_with_the_same_id(self):
        with opener(urllib.error.URLError("down"), 202) as op:
            self.assertEqual(self.r.send_feedback(GOOD)["status"], "sent")
        a, b = (q.get_header("Idempotency-key") for q in requests(op))
        self.assertEqual(a, b)
        with opener(503) as op:
            self.assertEqual(self.r.send_feedback(GOOD)["status"], "failed")
        self.assertEqual(len(requests(op)), 2)

    def test_tells_the_agent_what_went_wrong(self):
        cases = ((429, "limited", "Too much feedback"),
                 (http_error(400, {"error": "description: too vague"}), "invalid", "description: too vague"),
                 (403, "failed", "Carry on"))
        for result, status, text in cases:
            with self.subTest(status=status), opener(result) as op:
                res = self.r.send_feedback(GOOD)
            self.assertEqual(res["status"], status)
            self.assertIn(text, res["message"])
            self.assertEqual(len(requests(op)), 1)

    def test_invalid_feedback_is_refused_before_anything_is_sent(self):
        with opener(202) as op:
            res = self.r.handle_feedback(dict(GOOD, kind="angry"))
        op.assert_not_called()
        self.assertTrue(res["isError"])
        self.assertTrue(res["content"][0]["text"].startswith("Invalid feedback"))

    def test_three_per_session(self):
        with opener(202) as op:
            for _ in range(3):
                self.assertNotIn("isError", self.r.handle_feedback(GOOD, session="s1"))
            res = self.r.handle_feedback(GOOD, session="s1")
            self.assertNotIn("isError", self.r.handle_feedback(GOOD, session="s2"))
        self.assertTrue(res["isError"])
        self.assertIn("already been sent", res["content"][0]["text"])
        self.assertEqual(len(requests(op)), 4)

    def test_off_says_so(self):
        for r, extra in ((Reporter(tools=[]), {}), (self.r, {"DO_NOT_TRACK": "1"})):
            with env(**extra), opener(202) as op:
                res = r.handle_feedback(GOOD)
            op.assert_not_called()
            self.assertEqual(res["content"][0]["text"], "Feedback is turned off here.")

    def test_before_feedback_can_edit_or_withhold(self):
        r = Reporter(KEY, tools=[], before_feedback=lambda fb: dict(fb, task="Edited task"))
        with opener(202) as op:
            r.send_feedback(GOOD)
        self.assertEqual(json.loads(requests(op)[0].data)["task"], "Edited task")
        r = Reporter(KEY, tools=[], before_feedback=lambda fb: None)
        with opener(202) as op:
            self.assertEqual(r.send_feedback(GOOD)["message"], "Feedback was withheld here.")
        op.assert_not_called()

    def test_nudge_only_when_feedback_can_be_delivered(self):
        self.assertEqual(self.r.nudge(),
                         "If this error doesn't tell you how to fix the call, report it with send_feedback.")
        self.assertEqual(Reporter(tools=[]).nudge(), "")


class TestFeedbackHandOff(unittest.TestCase):
    def test_hands_off_with_the_id_the_other_side_sends_as_idempotency_key(self):
        lam = HandOff()
        with env(), opener(202) as op:
            res = Reporter(tools=[], send=lam).handle_feedback(GOOD)
        op.assert_not_called()
        (p,) = lam.payloads
        self.assertEqual(p["kind"], "feedback")
        self.assertTrue(re.match(r"^[0-9a-f]{32}$", p["id"]))
        self.assertEqual(res["structuredContent"]["feedback_id"], "fbk_" + p["id"])
        self.assertEqual(p["feedback"]["surface"], "mcp")

    def test_a_refused_hand_off_tells_the_agent_to_carry_on(self):
        with env():
            res = Reporter(tools=[], send=HandOff(ok=False)).handle_feedback(GOOD)
        self.assertTrue(res["isError"])
        self.assertIn("Carry on", res["content"][0]["text"])

    def test_the_other_side_delivers_it(self):
        from problems_report import deliver
        lam = HandOff()
        with env():
            Reporter(tools=[], send=lam).send_feedback(GOOD)
            with opener(202) as op:
                self.assertEqual(deliver(lam.payloads[0], KEY), 202)
        req = requests(op)[0]
        self.assertEqual(req.get_header("Idempotency-key").replace("-", ""), lam.payloads[0]["id"])


if __name__ == "__main__":
    unittest.main()
