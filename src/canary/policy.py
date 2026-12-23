"""The release rules: what the evidence must look like to advance, promote or roll back. No I/O here."""

import math
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Annotated, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, field_validator

from canary.stats import log_e_value

Cell = tuple[int, int, int]  # (label, stable decision, canary decision)
Action = Literal["hold", "advance", "promote", "rollback"]


class Policy(BaseModel):
    """Fixed when the rollout starts. Changing it halfway would void the statistical guarantee."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    stages: tuple[int, ...] = (0, 10, 50)  # % of users on the canary; 0 = shadow only
    min_stage_samples: int = Field(default=200, ge=1)
    min_stage_labels: int = Field(default=200, ge=1)  # known outcomes from this stage before the next one
    alpha: float = Field(default=0.05, gt=0, lt=0.5)
    margin: float = Field(default=0.01, gt=0, lt=0.5)  # extra cost per decision we are willing to accept
    false_alarm_cost: float = Field(default=0.25, gt=0, le=1)  # a missed default costs 1
    max_extra_failure_rate: float = Field(default=0.01, gt=0, lt=0.5)  # judged over the whole rollout
    max_lost_share: float = Field(default=0.05, ge=0, lt=1)  # comparisons that may be missing
    max_pairs: int = Field(default=10_000, ge=100)
    max_duration_s: Annotated[float, Field(gt=0)] = 1800
    slow_ms: float = Field(default=250, gt=0)
    error_window: int = Field(default=200, ge=10)
    max_excess_errors: int = Field(default=5, ge=0)
    # Longer than the error window: one short pause makes many requests in a row slow.
    latency_window: int = Field(default=1000, ge=10)
    max_excess_slow: int = Field(default=100, ge=0)

    @field_validator("stages")
    @classmethod
    def ascending_shares(cls, stages: tuple[int, ...]) -> tuple[int, ...]:
        if not stages or list(stages) != sorted(set(stages)) or stages[0] < 0 or stages[-1] >= 100:
            raise ValueError("stages must be increasing percentages from 0 to 99")
        return stages


@dataclass(frozen=True)
class Evidence:
    cells: Mapping[Cell, int] = field(default_factory=dict)  # labelled requests scored by both models
    requests: int = 0  # all comparisons of this rollout, labelled or not
    canary_only_failed: int = 0
    stable_only_failed: int = 0
    lost: int = 0  # comparisons a gateway had to drop
    stage_samples: int = 0
    stage_labels: int = 0
    excess_errors: int = 0  # canary failures minus stable failures, last `error_window` requests
    excess_slow: int = 0  # the same for slow answers, last `latency_window` requests
    age_s: float = 0.0


@dataclass(frozen=True)
class Decision:
    action: Action
    reason: str
    pairs: int
    mean_gain: float  # average cost saved per decision by the canary
    e_acceptable: float  # log evidence that the canary is not worse than stable by more than the margin
    e_worse: float  # log evidence that it is
    e_reliable: float = 0.0  # the same two for failures instead of cost
    e_unreliable: float = 0.0
    lost_share: float = 0.0


def cost(label: int, decision: int, false_alarm_cost: float) -> float:
    if label == decision:
        return 0.0
    return 1.0 if label == 1 else false_alarm_cost


def decide(policy: Policy, stage: int, evidence: Evidence) -> Decision:
    gains = [
        cost(label, stable, policy.false_alarm_cost) - cost(label, canary, policy.false_alarm_cost)
        for label, stable, canary in evidence.cells
    ]
    counts = list(evidence.cells.values())
    pairs = sum(counts)
    differ = [evidence.canary_only_failed, evidence.stable_only_failed]
    e_acceptable, e_worse = _both_directions(gains, counts, policy.margin)
    e_reliable, e_unreliable = _both_directions(
        [-1.0, 1.0, 0.0], [*differ, evidence.requests - sum(differ)], policy.max_extra_failure_rate
    )
    seen = Decision(
        action="hold",
        reason="collecting",
        pairs=pairs,
        mean_gain=sum(gain * count for gain, count in zip(gains, counts, strict=True)) / max(pairs, 1),
        e_acceptable=e_acceptable,
        e_worse=e_worse,
        e_reliable=e_reliable,
        e_unreliable=e_unreliable,
        lost_share=evidence.lost / max(evidence.lost + evidence.requests, 1),
    )
    action, reason = _choose(policy, stage, evidence, seen)
    return replace(seen, action=action, reason=reason)


def _both_directions(gains: list[float], counts: list[int], margin: float) -> tuple[float, float]:
    """Log evidence that the average gain is above -margin, and that it is below -margin."""
    values, times = np.array(gains or [0.0]), np.array(counts or [0])
    return float(log_e_value(values, times, -margin)), float(log_e_value(-values, times, margin))


def _choose(policy: Policy, stage: int, evidence: Evidence, seen: Decision) -> tuple[Action, str]:
    proof = math.log(1 / policy.alpha)
    is_complete = seen.lost_share <= policy.max_lost_share
    is_proven = is_complete and seen.e_acceptable >= proof and seen.e_reliable >= proof
    stops = {
        "errors": evidence.excess_errors > policy.max_excess_errors,
        "latency": evidence.excess_slow > policy.max_excess_slow,
        "quality_worse": seen.e_worse >= proof,
        "unreliable": seen.e_unreliable >= proof,
        "inconclusive": seen.pairs >= policy.max_pairs and not is_proven,
        "timed_out": evidence.age_s > policy.max_duration_s,
    }
    for reason, is_hit in stops.items():
        if is_hit:
            return "rollback", reason
    extra_failures = evidence.canary_only_failed - evidence.stable_only_failed
    looks_harmless = (
        seen.mean_gain >= -policy.margin
        and extra_failures <= policy.max_extra_failure_rate * evidence.requests
    )
    has_enough = (
        evidence.stage_samples >= policy.min_stage_samples
        and evidence.stage_labels >= policy.min_stage_labels
    )
    if not (has_enough and is_complete and looks_harmless):
        return "hold", "collecting"
    if stage < len(policy.stages) - 1:
        return "advance", "stage_healthy"
    return ("promote", "quality_acceptable") if is_proven else ("hold", "collecting")
