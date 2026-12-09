"""Issue #218 item 1, 2, 5 unit tests: question-scoped fact weights, label numbers, and question-given numbers."""
from __future__ import annotations

import sys
import unittest
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace as NS

_REPO = Path(__file__).resolve().parents[2]
for _sub in (_REPO, _REPO / "db", _REPO / "services" / "api", _REPO / "services" / "parser", _REPO / "contracts", _REPO / "scoring"):
    if _sub.exists() and str(_sub) not in sys.path:
        sys.path.insert(0, str(_sub))

from lab_api import judge_run
from lab_api.method_judge import JudgeVerdict, span_check


def _derive(facts, answer, verdict_facts, scopes=None, question="", weights=None):
    derive = judge_run.make_judge_hooks(None, None)[1].derive
    n = len(facts)
    w = weights or [Fraction(1, n)] * n
    it = {
        "qkey": "q-218",
        "ordinal": 1,
        "question": question,
        "facts": facts,
        "weights": w,
        "fact_scopes": scopes,
        "response": NS(answer=NS(text=answer), citations=[NS(claim_id="c1", hit_id="h1")]),
        "claims": [["c1", answer, ["h1"]]],
    }
    verdict = JudgeVerdict(facts=tuple(verdict_facts), claims=(("c1", True, ("h1",)),))
    return {r.metric: r for r in derive(it, verdict, "g1+llm-judge-1")}


class Issue218NumberAndScopeTests(unittest.TestCase):
    def test_step_n_label_number_ignored_when_unasked_and_answer_equals_reference(self) -> None:
        question = "How do you safely power off the main breaker?"
        fact = "Turn off the auxiliary switch is step 4 of the shutdown sequence"
        answer = "Turn off the auxiliary switch."
        self.assertEqual(span_check(fact, answer, question, answer), ("ok", ""))
        out = _derive([fact], answer, [("f1", "stated", answer)], question=question)
        self.assertEqual(out["correctness"].status, "scored")
        self.assertEqual(out["correctness"].raw_value, 100.0)
        self.assertEqual(out["correctness"].reason_codes, [])

    def test_step_n_label_number_required_when_question_asks_which_step(self) -> None:
        question = "Which step of the shutdown sequence turns off the auxiliary switch?"
        fact = "Turn off the auxiliary switch is step 4 of the shutdown sequence"
        answer = "Turn off the auxiliary switch."
        self.assertEqual(span_check(fact, answer, question, answer), ("missing", "number_absent"))

    def test_question_given_threshold_kept_even_with_extra_note_number_in_span(self) -> None:
        question = "When temperature exceeds 80°C, what happens?"
        fact = "Above 80°C, the safety relay trips after 5 seconds"
        answer = "The safety relay trips after 5 seconds (see item 2)."
        self.assertEqual(span_check(fact, answer, question, answer), ("ok", ""))

    def test_alarm_detection_only_context_facts_excluded_from_correctness(self) -> None:
        question = "What detection condition triggers the coolant alarm?"
        facts = [
            "Alarm ID is 42",
            "Alarm severity is critical",
            "Triggered when coolant flow drops below 12 L/min",
        ]
        answer = "Triggered when coolant flow drops below 12 L/min."
        out = _derive(
            facts,
            answer,
            [("f1", "missing", ""), ("f2", "missing", ""), ("f3", "stated", answer)],
            scopes=["context", "context", "asked"],
            weights=[Fraction(1, 3), Fraction(1, 3), Fraction(1, 3)],
            question=question,
        )
        self.assertEqual(out["correctness"].status, "scored")
        self.assertEqual(out["correctness"].raw_value, 100.0)
        self.assertEqual(out["correctness"].reason_codes, [])

    def test_zero_asked_facts_produces_error_never_fake_zero_or_hundred(self) -> None:
        out = _derive(
            ["Alarm ID is 42"],
            "Alarm ID is 42.",
            [("f1", "stated", "Alarm ID is 42.")],
            scopes=["context"],
            question="What is the recovery action?",
        )
        self.assertEqual(out["correctness"].status, "error")
        self.assertIn("no_asked_fact", out["correctness"].reason_codes)

    def test_wrong_numbers_must_still_fail(self) -> None:
        self.assertEqual(
            span_check("Above 80°C, the relay trips after 5 seconds", "Relay trips after 9 seconds", "When temperature exceeds 80°C, what happens?"),
            ("missing", "number_absent"),
        )
        self.assertEqual(
            span_check("Trips above 80°C", "Trips above 90°C", "When does it trip above 80°C?"),
            ("missing", "number_absent"),
        )
        # Codex P1 regression: substituting a question-given number while matching another required number must still fail
        self.assertEqual(
            span_check(
                "Above 80°C, the safety relay trips after 5 seconds.",
                "Above 90°C, the safety relay trips after 5 seconds.",
                "When temperature exceeds 80°C, what happens?",
            ),
            ("missing", "number_absent"),
        )
        out = _derive(
            ["Above 80°C, the safety relay trips after 5 seconds."],
            "Above 90°C, the safety relay trips after 5 seconds.",
            [("f1", "stated", "Above 90°C, the safety relay trips after 5 seconds.")],
            question="When temperature exceeds 80°C, what happens?",
        )
        self.assertEqual(out["correctness"].raw_value, 0.0)
        self.assertIn("judge_overruled_by_number_check", out["correctness"].reason_codes)
        self.assertEqual(
            span_check("Text on page 1 takes 5 ms", "Text on page 7 takes 5 ms", "What happens in test 1?"),
            ("missing", "number_absent"),
        )
        # Codex P1 regressions: conflicting named identifiers must fail even when question names the identifier
        self.assertEqual(
            span_check("Alarm 42 trips after 5 seconds", "Alarm 99 trips after 5 seconds", "What does alarm 42 do?"),
            ("missing", "number_absent"),
        )
        alarm_out = _derive(
            ["Alarm 42 trips after 5 seconds"],
            "Alarm 99 trips after 5 seconds",
            [("f1", "stated", "Alarm 99 trips after 5 seconds")],
            question="What does alarm 42 do?",
        )
        self.assertEqual(alarm_out["correctness"].raw_value, 0.0)
        self.assertIn("judge_overruled_by_number_check", alarm_out["correctness"].reason_codes)
        self.assertEqual(
            span_check("Step 4 turns off the auxiliary switch", "Step 9 turns off the auxiliary switch", "What happens in step 4?"),
            ("missing", "number_absent"),
        )
        step_out = _derive(
            ["Step 4 turns off the auxiliary switch"],
            "Step 9 turns off the auxiliary switch",
            [("f1", "stated", "Step 9 turns off the auxiliary switch")],
            question="What happens in step 4?",
        )
        self.assertEqual(step_out["correctness"].raw_value, 0.0)
        self.assertIn("judge_overruled_by_number_check", step_out["correctness"].reason_codes)
        self.assertEqual(
            span_check("Text on page 1", "Text on page 7", "Which statement says Text on pg (variant 1)?"),
            ("missing", "number_absent"),
        )


if __name__ == "__main__":
    unittest.main()
