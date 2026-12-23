"""The release rules: what the evidence must look like to advance, promote or roll back. No I/O here."""

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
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
    alpha: float = Field(default=0.05, gt=0, lt=0.5)
    margin: float = Field(default=0.01, gt=0, lt=0.5)  # extra cost per decision we are willing to accept
    false_alarm_cost: float = Field(default=0.25, gt=0, le=1)  # a missed default costs 1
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
    stage_samples: int = 0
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


def cost(label: int, decision: int, false_alarm_cost: float) -> float:
    if label == decision:
        return 0.0
    return 1.0 if label == 1 else false_alarm_cost


def decide(policy: Policy, stage: int, evidence: Evidence) -> Decision:
    gains = np.array(
        [
            cost(label, stable, policy.false_alarm_cost) - cost(label, canary, policy.false_alarm_cost)
            for label, stable, canary in evidence.cells
        ]
        or [0.0]
    )
    counts = np.array(list(evidence.cells.values()) or [0])
    pairs = int(counts.sum())
    e_acceptable = float(log_e_value(gains, counts, -policy.margin))
    e_worse = float(log_e_value(-gains, counts, policy.margin))
    action, reason = _choose(policy, stage, evidence, pairs, e_acceptable, e_worse)
    mean_gain = float(gains @ counts) / max(pairs, 1)
    return Decision(action, reason, pairs, mean_gain, e_acceptable, e_worse)


def _choose(
    policy: Policy, stage: int, evidence: Evidence, pairs: int, e_acceptable: float, e_worse: float
) -> tuple[Action, str]:
    proof = math.log(1 / policy.alpha)
    is_acceptable = e_acceptable >= proof
    stage_done = evidence.stage_samples >= policy.min_stage_samples
    is_last = stage == len(policy.stages) - 1
    stops = {
        "errors": evidence.excess_errors > policy.max_excess_errors,
        "latency": evidence.excess_slow > policy.max_excess_slow,
        "quality_worse": e_worse >= proof,
        "inconclusive": pairs >= policy.max_pairs and not is_acceptable,
        "timed_out": evidence.age_s > policy.max_duration_s,
    }
    for reason, is_hit in stops.items():
        if is_hit:
            return "rollback", reason
    if is_last and stage_done and is_acceptable:
        return "promote", "quality_acceptable"
    if not is_last and stage_done:
        return "advance", "stage_healthy"
    return "hold", "collecting"
