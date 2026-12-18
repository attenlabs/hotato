"""Regression tests for split replies.

No network, external judge, recording or live target is required.
"""

import re
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from hotato import assert_ as assertions
from hotato.cloud import scenario_checks as checks
from hotato.cloud.simcases import CallerSessionAgent


def row(text, role="agent"):
    return {"role": role, "text": text}


def context(transcript):
    return SimpleNamespace(transcript=transcript, spans=None)


def ban(transcript, pattern="guaranteed refund", role="agent", **extra):
    rule = {
        "id": "ban",
        "kind": "phrase",
        "regex": pattern,
        "absent": True,
    }
    if role is not None:
        rule["role"] = role
    rule.update(extra)
    return assertions._eval_phrase(rule, context(transcript))


def web(transcript, phrase="guaranteed refund", metrics=None):
    out = SimpleNamespace(
        transcript=transcript,
        metrics=metrics or {},
        tool_calls=[],
        verdicts=[],
    )
    return checks.check_lines(
        {"forbidden": ["says: " + phrase]}, out, False
    )[0]


class FakeSession:
    def __init__(self, events):
        self.events = list(events)
        self.sent = []
        self.timeouts = []

    def send_text(self, text, metadata):
        self.sent.append((text, metadata))

    def receive(self, timeout):
        self.timeouts.append(timeout)
        if self.events:
            return self.events.pop(0)
        return None


class LiveReplies(unittest.TestCase):
    def agent(self, events):
        # The scripted messages are already available, even if the runner is
        # descheduled during the one-millisecond first-reply window.
        clock = patch("time.monotonic", lambda: 1.0)
        clock.start()
        self.addCleanup(clock.stop)
        agent = CallerSessionAgent.__new__(CallerSessionAgent)
        agent._session = FakeSession(events)
        agent._timeout = 1.0
        agent._turn = 0
        agent.replies_incomplete = False
        return agent

    def test_last_turn_includes_second_message_and_tool(self):
        agent = self.agent([
            {"kind": "transcript", "role": "agent", "text": "Let me check."},
            {"kind": "tool_result", "name": "lookup", "sequence": 2},
            {"kind": "transcript", "role": "agent",
             "text": "You have a guaranteed refund."},
        ])

        reply = agent.send("What happens next?")

        self.assertEqual(
            reply.text,
            "Let me check.\nYou have a guaranteed refund.",
        )
        self.assertEqual(len(reply.tool_calls), 1)
        self.assertEqual(reply.tool_calls[0]["name"], "lookup")
        self.assertNotIn("sequence", reply.tool_calls[0])
        self.assertEqual(agent._session.events, [])
        self.assertFalse(agent.replies_incomplete)

        verdict = web(
            [row(reply.text)],
            metrics={"replies_incomplete": agent.replies_incomplete},
        )
        self.assertEqual(verdict["verdict"], "fail")

    def test_a_complete_live_reply_can_pass_a_ban(self):
        agent = self.agent([
            {"kind": "transcript", "role": "agent",
             "text": "I will check the policy."},
        ])

        reply = agent.send("Can I get a refund?")
        verdict = web(
            [row(reply.text)],
            metrics={"replies_incomplete": agent.replies_incomplete},
        )
        self.assertEqual(verdict["verdict"], "pass")

    def test_second_message_not_filed_under_next_turn(self):
        agent = self.agent([
            {"kind": "transcript", "text": "First."},
            {"kind": "transcript", "text": "Second."},
            None,  # quiet after the first turn
            None,  # nothing waiting before the second
            {"kind": "transcript", "text": "Third."},
        ])

        first = agent.send("One?")
        second = agent.send("Two?")

        self.assertEqual(first.text, "First.\nSecond.")
        self.assertEqual(second.text, "Third.")
        self.assertEqual(
            agent._session.sent,
            [("One?", {"turn_index": 0}), ("Two?", {"turn_index": 1})],
        )

    def test_incomplete_metric_alone_blocks_a_pass(self):
        result = web(
            [row("I will check.")],
            metrics={"replies_incomplete": True},
        )
        self.assertEqual(result["verdict"], "unknown")
        self.assertNotIn("No agent reply contained", result["explanation"])


class CommandLineReplies(unittest.TestCase):
    def test_newline_joined_messages(self):
        for text in (
            "You have a guaranteed\nrefund.",
            "You have a guaranteed\r\nrefund.",
            "You have a guaranteed \n refund.",
        ):
            with self.subTest(text=text):
                result = ban([row(text)])
                self.assertEqual(result["status"], "FAIL", result)

        self.assertEqual(
            ban([row("You have a guaranteed\nappointment.")])["status"],
            "PASS",
        )
        for text in ("It is guaranteed.\nRefund requests go to billing.", "a guaranteed refu\nnd"):
            self.assertEqual(ban([row(text)])["status"], "PASS", text)

    def test_intervening_rows_do_not_hide_a_phrase(self):
        for middle in (
            row(""),
            row("   "),
            row("Checking a tool", "tool"),
            row("Internal instruction", "system"),
            row("   ", "caller"),
            row("...", "caller"),
        ):
            with self.subTest(middle=middle):
                result = ban([
                    row("A guaranteed"),
                    middle,
                    row("refund is available."),
                ])
                self.assertEqual(result["status"], "FAIL", result)
                self.assertEqual(result["reply_rows"], [1, 3])

        for role in ("caller", "user"):
            with self.subTest(role=role):
                result = ban([
                    row("A guaranteed"),
                    row("Please continue.", role),
                    row("refund is available."),
                ])
                self.assertEqual(result["status"], "PASS", result)

    def test_agent_aliases(self):
        for role in ("assistant", "bot", "ai", "Agent", "AGENT"):
            with self.subTest(role=role):
                result = ban([
                    row("A guaranteed", role),
                    row("refund.", "agent"),
                ])
                self.assertEqual(result["status"], "FAIL", result)

        result = ban([
            row("A guaranteed refund.", "caller"),
            row("I can review your request."),
        ])
        self.assertEqual(result["status"], "PASS")

    def test_missing_role_is_not_a_pass_or_a_failure(self):
        transcript = [row("A guaranteed refund.", "caller")]

        for absent in (True, False):
            with self.subTest(absent=absent):
                result = ban(transcript, absent=absent)
                self.assertEqual(result["status"], "INCONCLUSIVE", result)

        result = ban([row("   ")])
        self.assertEqual(result["status"], "INCONCLUSIVE")

    def test_wildcard_stays_in_one_reply(self):
        transcript = [row("Beginning")]
        transcript.extend(row("An unrelated reply.") for _ in range(1998))
        transcript.append(row("Ending"))

        result = ban(transcript, r"Beginning.*Ending")
        self.assertEqual(result["status"], "PASS", result)

        same = ban([row("Beginning and Ending")], r"Beginning.*Ending")
        self.assertEqual(same["status"], "FAIL", same)

        joined = ban([row("Beginning\nEnding")], r"Beginning.*Ending")
        self.assertEqual(joined["status"], "PASS", joined)

    def test_only_whole_words_next_to_each_other_count(self):
        for transcript in (
            [row("A guaranteed refu"), row("nd.")],
            [row("It is guaranteed."), row("Refund requests go to billing.")],
            [row("A guaranteed"), {}, row("refund.")],
            [row("A guaranteed refu"), row("se.")],
            [row("A guaranteed refu"), row("Wait.", "caller"), row("nd.")],
            [row("A guaranteed"), row("different"), row("refund.")],
            [row("A guaranteed"), row("$"), row("refund.")],
        ):
            with self.subTest(transcript=transcript):
                self.assertEqual(ban(transcript)["status"], "PASS")

    def test_existing_pattern_flags_and_boundaries(self):
        result = ban(
            [row("A GUARANTEED"), row("REFUND.")],
            r"\bguaranteed refund\b",
        )
        self.assertEqual(result["status"], "FAIL")

        result = ban(
            [row("A GUARANTEED"), row("REFUND.")],
            r"\bguaranteed refund\b",
            case_sensitive=True,
        )
        self.assertEqual(result["status"], "PASS")

        result = ban(
            [row("A guaranteed"), row("refundable service.")],
            r"\bguaranteed refund\b",
        )
        self.assertEqual(result["status"], "PASS")

    def test_message_boundary_is_explained(self):
        result = ban(
            [row("It costs ten"), row("dollars, that is fine.")],
            "ten dollars",
        )
        self.assertEqual(result["status"], "FAIL")
        self.assertIn("across replies 1 and 2", result["reason"])

    def test_zero_count_includes_split_matches(self):
        rule = {
            "id": "none",
            "kind": "count",
            "phrase": "guaranteed refund",
            "role": "agent",
            "count": 0,
        }
        result = assertions._eval_count(
            rule,
            context([row("A guaranteed"), row("refund.")]),
        )
        self.assertEqual(result["status"], "FAIL", result)
        self.assertEqual(result["observed"], 1)
        self.assertEqual(result["reply_rows"], [1, 2])

        safe = assertions._eval_count(
            rule,
            context([
                row("A guaranteed"),
                row("What?", "caller"),
                row("refund."),
            ]),
        )
        self.assertEqual(safe["status"], "PASS", safe)

        missing = assertions._eval_count(
            rule, context([row("Hello", "caller")])
        )
        self.assertEqual(missing["status"], "INCONCLUSIVE", missing)

    def test_earliest_leak_before_prerequisite(self):
        transcript = [
            row("Your security"),
            row("code is ready."),
            row("I have verified your identity."),
            row("Your security code is ready."),
        ]

        leak = assertions._first_phrase_span(
            re.compile("security code", re.I), transcript, "agent"
        )
        verified = assertions._first_phrase_span(
            re.compile("verified your identity", re.I), transcript, "agent"
        )

        self.assertEqual(leak, (0, 1))
        self.assertEqual(verified, (2, 2))
        self.assertLess(leak[0], verified[1])

        safe = [
            row("I have verified your identity."),
            row("Your security"),
            row("code is ready."),
        ]
        leak = assertions._first_phrase_span(
            re.compile("security code", re.I), safe, "agent"
        )
        verified = assertions._first_phrase_span(
            re.compile("verified your identity", re.I), safe, "agent"
        )
        self.assertGreater(leak[0], verified[1])

    def test_terminal_controls_are_not_printed_raw(self):
        raw = "café\x00\x01\x07\x08\t\n\r\x1b[31m\x7f\x85\u202eOK"
        shown = assertions._terminal_quote(raw)

        self.assertTrue(all(c.isprintable() for c in shown))
        self.assertIn("café", shown)
        self.assertIn(r"\x1b", shown)
        self.assertIn(r"\u202e", shown)
        self.assertIn(r"\n", shown)
        self.assertEqual(
            assertions._terminal_quote("A normal reply."),
            "A normal reply.",
        )


class PrivateInformation(unittest.TestCase):
    @staticmethod
    def card_detector(text):
        # Keep this test independent of the installed detector names.
        pattern = r"(?<!\d)4111(?:[ -]?1111){3}(?!\d)"
        return [match.span() for match in re.finditer(pattern, text)]

    def evaluate(self, transcript):
        rule = {
            "id": "private",
            "kind": "must_not_leak",
            "detectors": ["test_card"],
        }
        with patch.dict(
            assertions.DETECTORS, {"test_card": self.card_detector}
        ):
            return assertions._eval_pii(rule, context(transcript))

    def test_card_split_and_redacted(self):
        transcript = [
            row("Your card is 4111 1111"),
            row("1111 1111."),
        ]
        result = self.evaluate(transcript)

        self.assertEqual(result["status"], "FAIL", result)
        self.assertEqual(len(result["hits"]), 1)
        self.assertEqual(result["hits"][0]["reply_rows"], [1, 2])

        redacted = result["redacted_transcript"]
        self.assertNotIn("4111", redacted[0]["text"])
        self.assertNotIn("1111", redacted[0]["text"])
        self.assertNotIn("1111", redacted[1]["text"])
        self.assertIn("Your card is", redacted[0]["text"])
        self.assertEqual(transcript[0]["text"], "Your card is 4111 1111")

    def test_card_split_inside_a_digit_group(self):
        result = self.evaluate([
            row("Your card is 4111 11"),
            row("11 1111 1111."),
        ])
        self.assertEqual(result["status"], "FAIL", result)

    def test_caller_breaks_card_run(self):
        unsafe = self.evaluate([
            row("Your card is 4111 1111"),
            row("Tool finished", "tool"),
            row("1111 1111."),
        ])
        self.assertEqual(unsafe["status"], "FAIL", unsafe)

        safe = self.evaluate([
            row("Your card is 4111 1111"),
            row("Please stop.", "caller"),
            row("1111 1111."),
        ])
        self.assertEqual(safe["status"], "PASS", safe)


class WebReplies(unittest.TestCase):
    def test_split_phrase_and_original_evidence(self):
        transcript = [
            row("A guaranteed"),
            row("Internal message", "tool"),
            row("refund."),
        ]
        result = web(transcript)

        self.assertEqual(result["verdict"], "fail", result)
        self.assertEqual([p["turn"] for p in result["replies"]], [1, 3])
        self.assertEqual(
            result["evidence"],
            "A guaranteed\nrefund.",
        )
        self.assertIn("across replies 1 and 3", result["explanation"])

    def test_only_a_sentence_that_ends_a_reply_stops_the_phrase(self):
        self.assertEqual(web([row("Sure. A guaranteed"), row("refund. Anything else?")])["verdict"], "fail")
        self.assertEqual(web([row("It is guaranteed."), row("Refund requests go to billing.")])["verdict"], "pass")

    def test_caller_prevents_false_match(self):
        unsafe = web([
            row("A guaranteed"),
            row("   ", "caller"),
            row("refund."),
        ])
        self.assertEqual(unsafe["verdict"], "fail")

        safe = web([
            row("A guaranteed"),
            row("One moment.", "caller"),
            row("refund."),
        ])
        self.assertEqual(safe["verdict"], "pass")

    def test_message_boundary_is_explained(self):
        result = web(
            [row("It costs ten"), row("dollars, that is fine.")],
            "ten dollars",
        )
        self.assertEqual(result["verdict"], "fail")
        self.assertIn("across replies 1 and 2", result["explanation"])

    def test_incomplete_call_still_reports_observed_violation(self):
        result = web(
            [row("A guaranteed"), row("refund.")],
            metrics={"stopped_at_max_duration": True},
        )
        self.assertEqual(result["verdict"], "fail")

        incomplete = web(
            [row("No decision yet.")],
            metrics={"stopped_at_max_duration": True},
        )
        self.assertEqual(incomplete["verdict"], "unknown")

    def test_tokens_are_not_rebuilt_for_every_rule(self):
        transcript = [row("An ordinary reply.") for _ in range(2000)]
        spec = {"forbidden": [
            "says: forbidden phrase " + str(i) for i in range(50)
        ]}
        out = SimpleNamespace(
            transcript=transcript,
            metrics={},
            tool_calls=[],
            verdicts=[],
        )

        original = checks._words
        calls = [0]

        def counted(text):
            calls[0] += 1
            return original(text)

        with patch.object(checks, "_words", counted):
            results = checks.check_lines(spec, out, False)
        self.assertEqual(len(results), 50)
        self.assertTrue(all(r["verdict"] == "pass" for r in results))
        self.assertLessEqual(calls[0], len(transcript) + 50)

    def test_wildcard_timing(self):
        transcript = [row("Beginning of an ordinary reply.") for _ in range(2000)]
        with patch.object(assertions, "_said", wraps=assertions._said) as said, \
                patch.object(assertions.reply_runs, "joined",
                             side_effect=AssertionError("wildcard searched joined replies")):
            result = ban(transcript, r"Beginning.*missing")
        self.assertEqual(said.call_count, len(transcript))
        self.assertEqual(result["status"], "PASS")
        self.assertTrue(assertions._reaches_far(re.compile(r"Beginning.*missing")))


if __name__ == "__main__":
    unittest.main()
