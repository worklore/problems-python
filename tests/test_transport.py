"""The wire format, and which failures are retried."""
import json
import unittest
from unittest import mock

from helpers import KEY, env, http_error, opener, requests
from problems_report import Retry, deliver

EVENT = {"id": "e1", "timestamp": "2026-11-24T00:00:00.000Z", "surface": "mcp",
         "operation": "get_story", "outcome": "success"}
FID = "0123456789abcdef0123456789abcdef"


class TestDeliver(unittest.TestCase):
    def test_events_wire_format(self):
        with env(), opener(202) as op:
            self.assertEqual(deliver({"kind": "events", "events": [EVENT]}, KEY), 202)
        (req,) = requests(op)
        self.assertEqual(req.full_url, "https://api.problems.dev/v1/events")
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.get_header("X-problems-key"), KEY)
        self.assertEqual(req.get_header("Content-type"), "application/json")
        self.assertEqual(json.loads(req.data), {"version": 1, "sdkVersion": "0.0.6", "events": [EVENT]})

    def test_feedback_wire_format_with_idempotency_key(self):
        with env(), opener(202) as op:
            deliver({"kind": "feedback", "id": FID, "feedback": {"task": "t"}}, KEY)
        (req,) = requests(op)
        self.assertEqual(req.full_url, "https://api.problems.dev/v1/feedback")
        self.assertEqual(req.get_header("Idempotency-key"), "01234567-89ab-cdef-0123-456789abcdef")
        self.assertEqual(json.loads(req.data), {"task": "t"})

    def test_feedback_url_follows_a_custom_endpoint(self):
        with env(), opener(202) as op:
            deliver({"kind": "feedback", "id": FID, "feedback": {}}, KEY, endpoint="http://localhost:8787/v1/events")
        self.assertEqual(requests(op)[0].full_url, "http://localhost:8787/v1/feedback")

    def test_a_batch_is_capped_at_50(self):
        with env(), opener(202) as op:
            deliver({"kind": "events", "events": [EVENT] * 80}, KEY)
        self.assertEqual(len(json.loads(requests(op)[0].data)["events"]), 50)

    def test_retryable_failures_raise(self):
        for status in (429, 500, 503):
            with self.subTest(status=status), env(), opener(status), self.assertRaises(Retry) as cm:
                deliver({"kind": "events", "events": [EVENT]}, KEY)
            self.assertEqual(cm.exception.status, status)
        with env(), opener(OSError("down")), self.assertRaises(Retry):
            deliver({"kind": "events", "events": [EVENT]}, KEY)

    def test_retry_after_is_read_and_capped(self):
        with env(), mock.patch("problems_report.transport._opener.open",
                               side_effect=http_error(429, headers={"retry-after": "600"})):
            with self.assertRaises(Retry) as cm:
                deliver({"kind": "events", "events": [EVENT]}, KEY)
        self.assertEqual(cm.exception.retry_after, 60.0)

    def test_other_4xx_is_returned_not_retried(self):
        for status in (400, 401, 403, 413):
            with env(), opener(status):
                self.assertEqual(deliver({"kind": "events", "events": [EVENT]}, KEY), status)

    def test_nothing_sent_without_key_payload_or_consent(self):
        cases = [({}, None, {"kind": "events", "events": [EVENT]}),
                 ({}, "pb_pub_short", {"kind": "events", "events": [EVENT]}),
                 ({"DO_NOT_TRACK": "1"}, KEY, {"kind": "events", "events": [EVENT]}),
                 ({"PROBLEMS_REPORTING": "off"}, KEY, {"kind": "events", "events": [EVENT]}),
                 ({}, KEY, {"kind": "events", "events": []}),
                 ({}, KEY, {"kind": "feedback", "id": "not-hex", "feedback": {}}),
                 ({}, KEY, {"kind": "other"}),
                 ({}, KEY, None)]
        for extra, key, payload in cases:
            with self.subTest(extra=extra, key=key, payload=payload), env(**extra), opener(202) as op:
                self.assertIsNone(deliver(payload, key))
                op.assert_not_called()


if __name__ == "__main__":
    unittest.main()
