from typing import Any

import pytest
from pydantic import ValidationError

from canary.policy import Evidence, Policy, decide

POLICY = Policy(stages=(0, 10, 50), min_stage_samples=100, min_stage_labels=100, max_pairs=5000)
LAST = 2
# (label, stable decision, canary decision) -> count. Label 1 = the customer defaulted.
BETTER = {(1, 0, 1): 200, (1, 1, 0): 20, (0, 0, 0): 780}
WORSE = {(1, 0, 1): 20, (1, 1, 0): 200, (0, 0, 0): 780}
SAME = {(0, 0, 0): 100, (1, 1, 1): 50}


def seen(**change: Any) -> Evidence:
    """A healthy stage: enough requests, enough labels, nobody failed, nothing lost."""
    healthy = {"cells": BETTER, "requests": 1000, "stage_samples": 100, "stage_labels": 100}
    return Evidence(**(healthy | change))


def test_good_canary_moves_up_one_stage_at_a_time_then_is_promoted() -> None:
    assert decide(POLICY, 0, seen()).action == "advance"
    assert decide(POLICY, 1, seen()).action == "advance"
    assert decide(POLICY, LAST, seen()).action == "promote"


def test_a_stage_needs_its_own_samples() -> None:
    assert decide(POLICY, LAST, seen(stage_samples=99)).action == "hold"


def test_last_stage_without_quality_proof_does_not_promote() -> None:
    assert decide(POLICY, LAST, seen(cells=SAME, stage_samples=1000)).action == "hold"


@pytest.mark.parametrize(
    ("evidence", "reason"),
    [
        (Evidence(cells=WORSE), "quality_worse"),
        (seen(excess_errors=6), "errors"),
        (seen(excess_slow=101), "latency"),
        (Evidence(cells=SAME, age_s=1801), "timed_out"),
        (Evidence(cells={(0, 1, 1): 5000}, stage_samples=9999), "inconclusive"),
    ],
)
def test_rollback_reasons(evidence: Evidence, reason: str) -> None:
    policy = POLICY.model_copy(update={"margin": 0.0001})
    decision = decide(policy, LAST, evidence)
    assert (decision.action, decision.reason) == ("rollback", reason)


@pytest.mark.parametrize("stage", [0, 1])
@pytest.mark.parametrize(
    "problem",
    [
        {"stage_labels": 99},  # outcomes are late: nobody knows yet whether the canary is any good
        {"cells": {(1, 1, 0): 3, (0, 0, 0): 97}},  # looks worse so far, though not proven
        {"canary_only_failed": 15},  # fails 1.5% more often so far, though not proven
        {"lost": 100},  # 9% of the comparisons are missing
    ],
)
def test_no_more_users_while_something_is_unknown_or_looks_bad(stage: int, problem: dict[str, Any]) -> None:
    assert decide(POLICY, stage, seen(**problem)).action == "hold"


def test_a_canary_that_fails_too_often_is_stopped_although_no_window_shows_it() -> None:
    decision = decide(POLICY, LAST, seen(requests=5000, canary_only_failed=100, excess_errors=4))
    assert (decision.action, decision.reason) == ("rollback", "unreliable")


def test_a_rare_failure_does_not_block_a_good_canary() -> None:
    assert decide(POLICY, LAST, seen(requests=5000, canary_only_failed=5)).action == "promote"


@pytest.mark.parametrize("problem", [{"requests": 100}, {"lost": 100}])
def test_no_promotion_without_proof_of_reliability_or_with_lost_evidence(problem: dict[str, Any]) -> None:
    assert decide(POLICY, LAST, seen(**problem)).action == "hold"


def test_guardrails_allow_a_few_failures() -> None:
    assert decide(POLICY, 0, Evidence(cells=SAME, excess_errors=5, excess_slow=100)).action == "hold"


def test_a_missed_default_costs_more_than_a_false_alarm() -> None:
    missed = decide(POLICY, 0, Evidence(cells={(1, 1, 0): 10}))
    false_alarm = decide(POLICY, 0, Evidence(cells={(0, 0, 1): 10}))
    assert missed.mean_gain == -1
    assert false_alarm.mean_gain == -POLICY.false_alarm_cost


@pytest.mark.parametrize("stages", [(), (50, 10), (10, 10), (0, 100), (-1,)])
def test_bad_stages_are_rejected(stages: tuple[int, ...]) -> None:
    with pytest.raises(ValidationError):
        Policy(stages=stages)
