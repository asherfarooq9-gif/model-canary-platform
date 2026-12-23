import pytest
from pydantic import ValidationError

from canary.policy import Evidence, Policy, decide

POLICY = Policy(stages=(0, 10, 50), min_stage_samples=100, max_pairs=5000)
LAST = 2
# (label, stable decision, canary decision) -> count. Label 1 = the customer defaulted.
BETTER = {(1, 0, 1): 200, (1, 1, 0): 20, (0, 0, 0): 780}
WORSE = {(1, 0, 1): 20, (1, 1, 0): 200, (0, 0, 0): 780}
SAME = {(0, 0, 0): 100, (1, 1, 1): 50}


def test_good_canary_moves_up_one_stage_at_a_time_then_is_promoted() -> None:
    seen = Evidence(cells=BETTER, stage_samples=100)
    assert decide(POLICY, 0, seen).action == "advance"
    assert decide(POLICY, 1, seen).action == "advance"
    assert decide(POLICY, LAST, seen).action == "promote"


def test_a_stage_needs_its_own_samples() -> None:
    assert decide(POLICY, LAST, Evidence(cells=BETTER, stage_samples=99)).action == "hold"


def test_last_stage_without_quality_proof_does_not_promote() -> None:
    assert decide(POLICY, LAST, Evidence(cells=SAME, stage_samples=1000)).action == "hold"


@pytest.mark.parametrize(
    ("evidence", "reason"),
    [
        (Evidence(cells=WORSE), "quality_worse"),
        (Evidence(cells=BETTER, stage_samples=100, excess_errors=6), "errors"),
        (Evidence(cells=BETTER, stage_samples=100, excess_slow=101), "latency"),
        (Evidence(cells=SAME, age_s=1801), "timed_out"),
        (Evidence(cells={(0, 1, 1): 5000}, stage_samples=9999), "inconclusive"),
    ],
)
def test_rollback_reasons(evidence: Evidence, reason: str) -> None:
    policy = POLICY.model_copy(update={"margin": 0.0001})
    decision = decide(policy, LAST, evidence)
    assert (decision.action, decision.reason) == ("rollback", reason)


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
