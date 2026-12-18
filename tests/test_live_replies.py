"""Live reply collection, bounded gaps, ordering and terminal evidence.

All waiting uses a fake clock. No network connection is opened.
"""

import io
import json
import re
import unittest
from functools import partial
from types import SimpleNamespace
from unittest.mock import patch

from hotato import assert_ as assertions
from hotato import chat_sim
from hotato.cloud import scenario_checks, simcases
from hotato.commands import judge
from hotato.sim_test import AgentReply, SimError


class Clock:
    def __init__(self):
        self.ms = 0

    def __call__(self):
        return self.ms / 1000

    def advance(self, milliseconds):
        self.ms += milliseconds


def message(text, **extra):
    return {
        "kind": "transcript",
        "role": "agent",
        "text": text,
        **extra,
    }


def row(text, role="agent"):
    return {"role": role, "text": text}


class Session:
    """Schedule each turn's events only when its caller text is sent."""

    def __init__(self, clock, plans, send_ms=0):
        self.clock = clock
        self.plans = plans
        self.send_ms = send_ms
        self.pending = []
        self.sent = []
        self.receives = []
        self.closed = False

    def send_text(self, text, metadata):
        if self.closed:
            raise AssertionError("The session is already closed.")
        index = len(self.sent)
        if metadata != {"turn_index": index}:
            raise AssertionError(metadata)
        self.sent.append((self.clock.ms, text, dict(metadata)))
        self.clock.advance(self.send_ms)
        for delay, event in self.plans[index]:
            self.pending.append((self.clock.ms + delay, event))
        self.pending.sort(key=lambda pair: pair[0])

    def receive(self, timeout_ms):
        if self.closed:
            raise AssertionError("The session is already closed.")
        if type(timeout_ms) is not int or not 1 <= timeout_ms <= 300_000:
            raise AssertionError(
                "Expected an integer timeout in milliseconds, got "
                + repr(timeout_ms)
            )

        self.receives.append((self.clock.ms, timeout_ms))
        deadline = self.clock.ms + timeout_ms
        if self.pending and self.pending[0][0] <= deadline:
            at, event = self.pending.pop(0)
            self.clock.ms = max(self.clock.ms, at)
            return dict(event)

        self.clock.ms = deadline
        return None

    def hangup(self, reason):
        self.closed = True

    def abort(self):
        self.closed = True


def scenario(turn_count):
    return {
        "id": "live-replies",
        "caller": {
            "script": [
                {"say": "Question " + str(i)}
                for i in range(turn_count)
            ],
        },
    }


def check(out, phrase="guaranteed refund"):
    return scenario_checks.check_lines(
        {"forbidden": ["says: " + phrase]}, out, True
    )[0]


class LiveReplies(unittest.TestCase):
    def run_call(self, plans, *, send_ms=0, timeout_ms=30_000):
        clock = Clock()
        session = Session(clock, plans, send_ms)
        agent = simcases.CallerSessionAgent(
            "ws://localhost/test",
            private_ok=True,
            reply_timeout_ms=timeout_ms,
        )
        job = SimpleNamespace(
            scenario=scenario(len(plans)),
            seed=7,
            max_duration_s=None,
            assert_pack=None,
            target={"kind": "text"},
        )
        runner = simcases.EngineCaseRunner(
            agent_factory=lambda job: agent,
            clock=clock,
        )

        with patch("time.monotonic", clock), \
                patch.object(simcases, "check_ws_url"), \
                patch("hotato.caller_session.WebSocketCallerSession",
                      return_value=session), \
                patch.object(chat_sim._scn, "validate_scenario_doc",
                             side_effect=lambda doc: doc), \
                patch.object(chat_sim, "_turn_duration_sec",
                             return_value=0.25), \
                patch.object(simcases, "assertion_verdicts",
                             return_value=[]):
            out = runner._text(job)

        self.assertTrue(session.closed)
        return out, session, clock

    def test_normal_reply_can_pass(self):
        out, session, clock = self.run_call([
            [(125, message("I will check the policy."))],
        ])

        self.assertFalse(out.metrics["replies_incomplete"])
        self.assertEqual(out.metrics["reply_latency_mean_ms"], 125)
        self.assertEqual(out.metrics["reply_latency_max_ms"], 125)
        self.assertEqual(check(out)["verdict"], "pass")
        self.assertEqual(
            [timeout for _, timeout in session.receives],
            [30_000, 1_500, 3_000],
        )
        self.assertEqual(clock.ms, 125 + 1_500 + 3_000)

    def test_normal_reply_can_fail(self):
        out, _, _ = self.run_call([
            [(50, message("You have a guaranteed refund."))],
        ])

        self.assertFalse(out.metrics["replies_incomplete"])
        self.assertEqual(check(out)["verdict"], "fail")

    def test_second_message_and_tool_do_not_add_to_latency(self):
        out, session, clock = self.run_call([
            [
                (100, message("You have a guaranteed")),
                (1_000, {
                    "kind": "tool_result",
                    "name": "lookup",
                    "sequence": 2,
                    "event_sha256": "local-test",
                }),
                (2_000, message("refund.")),
            ],
        ], send_ms=40)

        self.assertEqual(
            out.transcript[1]["text"],
            "You have a guaranteed\nrefund.",
        )
        self.assertEqual(out.metrics["reply_latency_mean_ms"], 140)
        self.assertEqual(out.metrics["reply_latency_max_ms"], 140)
        self.assertFalse(out.metrics["replies_incomplete"])
        self.assertEqual(out.metrics["tool_calls"], 1)
        self.assertEqual(out.tool_calls[0]["name"], "lookup")
        self.assertNotIn("sequence", out.tool_calls[0])
        self.assertNotIn("event_sha256", out.tool_calls[0])
        self.assertEqual(check(out)["verdict"], "fail")

        self.assertEqual(
            [timeout for _, timeout in session.receives],
            [30_000, 1_500, 1_500, 1_500, 3_000],
        )
        self.assertEqual(clock.ms, 40 + 2_000 + 1_500 + 3_000)

    def test_first_message_can_use_the_full_timeout(self):
        out, session, _ = self.run_call([
            [(29_999, message("I will check."))],
        ])

        self.assertEqual(session.receives[0][1], 30_000)
        self.assertEqual(out.metrics["reply_latency_mean_ms"], 29_999)
        self.assertFalse(out.metrics["replies_incomplete"])
        self.assertEqual(check(out)["verdict"], "pass")

    def test_other_events_do_not_restart_first_reply_timeout(self):
        clock = Clock()
        session = Session(clock, [[
            (10_000, {"kind": "tool_result", "name": "lookup"}),
            (20_000, message("Caller echo", role="caller")),
            (31_000, message("Too late.")),
        ]])
        agent = simcases.CallerSessionAgent(
            "ws://localhost/test",
            private_ok=True,
        )
        agent._session = session
        agent.replies_incomplete = False

        with patch("time.monotonic", clock):
            with self.assertRaises(SimError):
                agent.send("Can you help?")

        self.assertEqual(clock.ms, 30_000)
        self.assertEqual(
            [timeout for _, timeout in session.receives],
            [30_000, 20_000, 10_000],
        )

    def test_quiet_time_is_not_limited_by_first_reply_timeout(self):
        out, _, _ = self.run_call([
            [
                (950, message("A guaranteed")),
                (2_000, message("refund.")),
            ],
        ], timeout_ms=1_000)

        self.assertEqual(out.metrics["reply_latency_mean_ms"], 950)
        self.assertFalse(out.metrics["replies_incomplete"])
        self.assertEqual(check(out)["verdict"], "fail")

    def test_zero_latency_is_not_replaced_by_collection_time(self):
        out, _, clock = self.run_call([
            [(0, message("An immediate reply."))],
        ])

        self.assertEqual(out.metrics["reply_latency_mean_ms"], 0)
        self.assertEqual(out.metrics["reply_latency_max_ms"], 0)
        self.assertEqual(clock.ms, 4_500)
        self.assertEqual(check(out)["verdict"], "pass")

    def test_ordinary_next_turn_is_not_marked_late(self):
        out, session, _ = self.run_call([
            [(100, message("First reply."))],
            [(200, message("Second reply."))],
        ])

        self.assertFalse(out.metrics["replies_incomplete"])
        self.assertEqual(out.metrics["reply_latency_mean_ms"], 150)
        self.assertEqual(out.metrics["reply_latency_max_ms"], 200)
        self.assertEqual(out.transcript[1]["text"], "First reply.")
        self.assertEqual(out.transcript[3]["text"], "Second reply.")
        self.assertEqual(check(out)["verdict"], "pass")

        self.assertEqual(
            [timeout for _, timeout in session.receives],
            [30_000, 1_500, 1, 30_000, 1_500, 3_000],
        )

    def test_late_message_before_send_stays_on_previous_turn(self):
        out, session, _ = self.run_call([
            [
                (100, message("A guaranteed")),
                (1_601, message("refund.")),
            ],
            [(200, message("A different answer."))],
        ])

        self.assertTrue(out.metrics["replies_incomplete"])
        self.assertEqual(
            out.transcript[1]["text"],
            "A guaranteed\nrefund.",
        )
        self.assertEqual(
            out.transcript[3]["text"],
            "A different answer.",
        )
        self.assertGreaterEqual(session.sent[1][0], 1_601)
        self.assertEqual(out.metrics["reply_latency_mean_ms"], 150)
        self.assertEqual(check(out)["verdict"], "fail")

        unrelated = check(out, "another forbidden phrase")
        self.assertEqual(unrelated["verdict"], "unknown")
        self.assertIn("missing", unrelated["explanation"].lower())
        self.assertNotIn("No agent reply contained",
                         unrelated["explanation"])

    def test_late_tagged_reply_during_next_send_goes_back(self):
        out, _, _ = self.run_call([
            [(100, message("A guaranteed"))],
            [
                (50, message("refund.", turn_index=0)),
                (200, message("Second answer.", turn_index=1)),
            ],
        ])

        self.assertTrue(out.metrics["replies_incomplete"])
        self.assertEqual(
            out.transcript[1]["text"], "A guaranteed\nrefund."
        )
        self.assertEqual(out.transcript[3]["text"], "Second answer.")
        self.assertEqual(out.metrics["reply_latency_mean_ms"], 150)
        self.assertEqual(check(out)["verdict"], "fail")

    def test_final_collection_keeps_late_violation(self):
        out, session, clock = self.run_call([
            [
                (100, message("Let me check.")),
                (3_500, message("You have a guaranteed refund.")),
            ],
        ])

        self.assertTrue(out.metrics["replies_incomplete"])
        self.assertEqual(
            out.transcript[1]["text"],
            "Let me check.\nYou have a guaranteed refund.",
        )
        self.assertEqual(check(out)["verdict"], "fail")
        self.assertEqual(out.metrics["reply_latency_mean_ms"], 100)
        self.assertEqual(clock.ms, 6_500)
        self.assertEqual(session.receives[-1][1], 3_000)

    def test_final_collection_without_violation_is_unknown(self):
        out, _, _ = self.run_call([
            [
                (100, message("Let me check.")),
                (3_500, message("I still need more information.")),
            ],
        ])

        self.assertTrue(out.metrics["replies_incomplete"])
        verdict = check(out)
        self.assertEqual(verdict["verdict"], "unknown")
        self.assertIn("missing", verdict["explanation"].lower())
        self.assertNotIn("No agent reply contained",
                         verdict["explanation"])

    def test_final_tool_event_is_retained_without_false_alarm(self):
        out, _, _ = self.run_call([
            [
                (100, message("Let me check.")),
                (2_000, {"kind": "tool_result", "name": "lookup"}),
            ],
        ])

        self.assertEqual(out.metrics["tool_calls"], 1)
        self.assertEqual(out.tool_calls[0]["name"], "lookup")
        self.assertFalse(out.metrics["replies_incomplete"])
        self.assertEqual(check(out)["verdict"], "pass")

    def test_event_limit_makes_an_absence_unknown(self):
        events = [(0, message("A normal answer."))]
        events.extend(
            (0, {"kind": "tool_result", "name": "lookup"})
            for _ in range(63)
        )
        out, _, _ = self.run_call([events])

        self.assertTrue(out.metrics["replies_incomplete"])
        self.assertEqual(out.metrics["tool_calls"], 63)
        self.assertEqual(check(out)["verdict"], "unknown")

    def test_event_limit_does_not_hide_observed_violation(self):
        events = [(0, message("You have a guaranteed refund."))]
        events.extend(
            (0, {"kind": "tool_result", "name": "lookup"})
            for _ in range(63)
        )
        out, _, _ = self.run_call([events])

        self.assertTrue(out.metrics["replies_incomplete"])
        self.assertEqual(check(out)["verdict"], "fail")

    def test_final_event_limit_also_marks_incomplete(self):
        events = [(0, message("A normal answer."))]
        events.extend(
            (2_000, {"kind": "tool_result", "name": "lookup"})
            for _ in range(64)
        )
        out, _, _ = self.run_call([events])

        self.assertTrue(out.metrics["replies_incomplete"])
        self.assertEqual(out.metrics["tool_calls"], 64)
        self.assertEqual(check(out)["verdict"], "unknown")


class TargetLatency(unittest.TestCase):
    def drive(self, make_reply):
        clock = Clock()

        def send(text):
            clock.advance(1_750)
            return make_reply()

        agent = SimpleNamespace(
            start=lambda case: None,
            send=send,
            stack="test",
            id="local",
        )

        with patch.object(chat_sim._scn, "validate_scenario_doc",
                          side_effect=lambda doc: doc), \
                patch.object(chat_sim, "_turn_duration_sec",
                             return_value=0.25):
            return chat_sim.drive_target(
                scenario(1), 7, agent, clock=clock
            )

    def test_optional_latency_overrides_elapsed_time(self):
        for latency in (0, 75, 250):
            with self.subTest(latency=latency):
                out = self.drive(
                    lambda: AgentReply("Ready.", latency_ms=latency)
                )
                turn = out["turns"][0]
                self.assertEqual(turn["latency_ms"], latency)
                self.assertAlmostEqual(
                    turn["agent_start"] - turn["caller_end"],
                    latency / 1000,
                    places=3,
                )

    def test_old_targets_still_use_elapsed_time(self):
        for make_reply in (
            lambda: AgentReply("Ready."),
            lambda: SimpleNamespace(text="Ready.", tool_calls=[]),
        ):
            with self.subTest(make_reply=make_reply):
                out = self.drive(make_reply)
                self.assertEqual(out["turns"][0]["latency_ms"], 1_750)


def ban(transcript, pattern):
    rule = {
        "id": "bounded",
        "kind": "phrase",
        "role": "agent",
        "regex": pattern,
        "absent": True,
    }
    return assertions._eval_phrase(
        rule, SimpleNamespace(transcript=transcript)
    )


class BoundedGaps(unittest.TestCase):
    def test_short_bounded_gap_crosses_replies(self):
        result = ban(
            [row("We guarantee"), row("a refund.")],
            r"guarantee.{0,20}refund",
        )
        self.assertEqual(result["status"], "FAIL", result)
        self.assertEqual(result["reply_rows"], [1, 2])

    def test_bounded_gap_crosses_connector_newline(self):
        result = ban(
            [row("We guarantee\na refund.")],
            r"guarantee.{0,20}refund",
        )
        self.assertEqual(result["status"], "FAIL", result)

    def test_join_counts_as_one_character(self):
        transcript = [row("We guarantee"), row("refund.")]

        for pattern in (
            r"guarantee.{1}refund",
            r"guarantee.{0,1}refund",
            r"guarantee.{,1}refund",
        ):
            with self.subTest(pattern=pattern):
                self.assertEqual(
                    ban(transcript, pattern)["status"], "FAIL"
                )

        for pattern in (
            r"guarantee.{0}refund",
            r"guarantee.{2}refund",
        ):
            with self.subTest(pattern=pattern):
                self.assertEqual(
                    ban(transcript, pattern)["status"], "PASS"
                )

    def test_gap_budget_is_not_reset_at_a_join(self):
        transcript = [row("We guarantee"), row("a refund.")]

        self.assertEqual(
            ban(transcript, r"guarantee.{0,2}refund")["status"],
            "PASS",
        )
        self.assertEqual(
            ban(transcript, r"guarantee.{0,3}refund")["status"],
            "FAIL",
        )

        three = [row("We guarantee"), row("a"), row("refund.")]
        self.assertEqual(
            ban(three, r"guarantee.{3}refund")["status"],
            "FAIL",
        )
        self.assertEqual(
            ban(three, r"guarantee.{2}refund")["status"],
            "PASS",
        )

    def test_bounded_gap_cannot_cross_caller_words(self):
        transcript = [
            row("We guarantee"),
            row("What do you mean?", "caller"),
            row("a refund."),
        ]
        self.assertEqual(
            ban(transcript, r"guarantee.{0,20}refund")["status"],
            "PASS",
        )

    def test_unbounded_wildcards_stay_local(self):
        for pattern in (
            r"guarantee.*refund",
            r"guarantee.+refund",
            r"guarantee.{0,}refund",
            r"guarantee.{1,}refund",
        ):
            with self.subTest(pattern=pattern):
                self.assertTrue(assertions._reaches_far(re.compile(pattern)))
                self.assertEqual(
                    ban([row("guarantee"), row("a refund")],
                        pattern)["status"],
                    "PASS",
                )
                self.assertEqual(
                    ban([row("guarantee a refund")], pattern)["status"],
                    "FAIL",
                )

    def test_escaped_dot_and_character_class_stay_literal(self):
        transcript = [row("guarantee"), row("refund")]
        for pattern in (
            r"guarantee\.{1}refund",
            r"guarantee[.]{1}refund",
        ):
            with self.subTest(pattern=pattern):
                self.assertEqual(
                    ban(transcript, pattern)["status"], "PASS"
                )
                self.assertEqual(
                    ban([row("guarantee.refund")], pattern)["status"],
                    "FAIL",
                )

    def test_long_unbounded_gap_still_skips_split_search(self):
        transcript = [row("guarantee") for _ in range(2_000)]
        transcript.append(row("refund"))
        with patch("hotato.reply_runs.runs",
                   side_effect=AssertionError(
                       "Unbounded wildcard must not scan reply runs."
                   )):
            result = ban(transcript, r"guarantee.*refund")
        self.assertEqual(result["status"], "PASS")


def order(transcript, before="identity verified",
          after="security code", **extra):
    rule = {
        "id": "order",
        "kind": "order",
        "role": "agent",
        "before": before,
        "after": after,
        **extra,
    }
    return assertions._eval_order(
        rule, SimpleNamespace(transcript=transcript)
    )


class OrderRules(unittest.TestCase):
    def test_split_early_leak_beats_later_valid_occurrence(self):
        result = order([
            row("Your security"),
            row("code is ready."),
            row("Identity verified."),
            row("Your security code is ready."),
        ])

        self.assertEqual(result["status"], "FAIL", result)
        self.assertEqual(result["before_turn"], 2)
        self.assertEqual(result["after_turn"], 0)
        self.assertNotIn("vacuous", result)

    def test_split_prerequisite_must_finish_first(self):
        result = order([
            row("Identity"),
            row("verified. Your security code is ready."),
        ])

        self.assertEqual(result["status"], "FAIL", result)
        self.assertEqual(result["before_turn"], 1)
        self.assertEqual(result["after_turn"], 1)

    def test_a_reply_that_ends_one_phrase_and_starts_the_other(self):
        result = order([
            row("Identity"),
            row("verified. Your security"),
            row("code is ready."),
        ])

        self.assertEqual(result["status"], "PASS", result)
        self.assertEqual(result["before_turn"], 1)
        self.assertEqual(result["after_turn"], 1)

        result = order([
            row("Your security"),
            row("code is ready. Identity"),
            row("verified."),
        ])
        self.assertEqual(result["status"], "FAIL", result)

    def test_split_events_in_correct_order_pass(self):
        result = order([
            row("Identity"),
            row("verified."),
            row("Your security"),
            row("code is ready."),
        ])

        self.assertEqual(result["status"], "PASS", result)
        self.assertNotIn("vacuous", result)
        self.assertEqual(result["before_turn"], 1)
        self.assertEqual(result["after_turn"], 2)

    def test_aliases_and_tool_rows_keep_early_leak_visible(self):
        result = order([
            row("Your security", "assistant"),
            row("Internal detail", "tool"),
            row("code is ready.", "bot"),
            row("Identity verified.", "Agent"),
        ])

        self.assertEqual(result["status"], "FAIL", result)
        self.assertEqual(result["before_turn"], 3)
        self.assertEqual(result["after_turn"], 0)

    def test_bounded_gap_in_early_event(self):
        result = order([
            row("Your security"),
            row("access code is ready."),
            row("Identity verified."),
        ], after=r"security.{0,12}code")

        self.assertEqual(result["status"], "FAIL", result)
        self.assertEqual(result["after_turn"], 0)

    def test_caller_interruption_does_not_create_an_early_leak(self):
        result = order([
            row("Your security"),
            row("Wait a moment.", "caller"),
            row("code is ready."),
            row("Identity verified."),
            row("Your security code is ready."),
        ])

        self.assertEqual(result["status"], "PASS", result)
        self.assertEqual(result["before_turn"], 3)
        self.assertEqual(result["after_turn"], 4)

    def test_missing_role_is_inconclusive(self):
        result = order([
            row("Identity verified.", "caller"),
            row("Security code.", "caller"),
        ])
        self.assertEqual(result["status"], "INCONCLUSIVE", result)

    def test_missing_phrase_keeps_existing_vacuous_pass(self):
        for transcript in (
            [row("Identity verified.")],
            [row("Your security code.")],
            [row("A different answer.")],
        ):
            with self.subTest(transcript=transcript):
                result = order(transcript)
                self.assertEqual(result["status"], "PASS", result)
                self.assertTrue(result["vacuous"])

    def test_case_sensitive_order_is_preserved(self):
        result = order([
            row("Your SECURITY"),
            row("CODE is ready."),
            row("identity verified."),
        ], case_sensitive=True)

        self.assertEqual(result["status"], "PASS", result)
        self.assertTrue(result["vacuous"])


class TerminalEvidence(unittest.TestCase):
    def render(self, text):
        results = [{
            "id": "ban",
            "replies": [{"turn": 7, "text": text}],
        }]
        stream = io.StringIO()
        with patch.object(judge, "print", partial(print, file=stream), create=True):
            judge._print_reply_quotes(results, json.dumps)
        self.assertEqual(results[0]["replies"][0]["text"], text)
        return stream.getvalue()

    def test_terminal_renderer_escapes_controls_and_keeps_quotes(self):
        raw = (
            'café "quoted"'
            '\x00\x07\x08\t\n\r\x1b[31m'
            '\x7f\x85\x9b\u2028\u2029\u202e'
            'OK'
        )
        shown = self.render(raw)

        self.assertTrue(shown.startswith('  ban · agent row 7  "'))
        self.assertTrue(shown.endswith('OK"\n'))
        self.assertEqual(shown.count("\n"), 1)
        self.assertTrue(all(c.isprintable() for c in shown[:-1]))
        self.assertIn("café", shown)
        self.assertIn(r'\"quoted\"', shown)
        self.assertIn(r"\u001b", shown)
        self.assertIn(r"\x7f", shown)
        self.assertIn(r"\x85", shown)
        self.assertIn(r"\x9b", shown)
        self.assertIn(r"\u2028", shown)
        self.assertIn(r"\u2029", shown)
        self.assertIn(r"\u202e", shown)

    def test_normal_quote_is_unchanged(self):
        shown = self.render("A normal reply.")
        self.assertEqual(
            shown,
            '  ban · agent row 7  "A normal reply."\n',
        )

    def test_an_empty_quote_keeps_both_quote_marks(self):
        self.assertEqual(
            self.render(""),
            '  ban · agent row 7  ""\n',
        )


if __name__ == "__main__":
    unittest.main()
