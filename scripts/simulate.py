"""Does looking at the data after every batch cause bad models to be promoted? Measure it.

    uv run python scripts/simulate.py                   # writes out/simulation.json
    uv run python scripts/simulate.py --out reports     # refresh the committed report

Three rules see the same simulated releases:
  ours           the shipped `decide()` with the default policy, stages included, checked every 50 labels
  naive_peeking  an ordinary 5% z-test, checked every 50 labels, stopping at the first "significant" result
  one_look       the same z-test, but looked at once, after the last label
"""

import argparse
import json
from pathlib import Path
from typing import Any

import numpy as np

from canary.artifacts import load_model
from canary.policy import Cell, Evidence, Policy, cost, decide

ROOT = Path(__file__).parents[1]
POLICY = Policy()
SEED = 7
LOOK_EVERY = 50
Z_5_PERCENT = 1.6449
VALUES = np.array([-1.0, -POLICY.false_alarm_cost, 0.0, POLICY.false_alarm_cost, 1.0])
# The same five gains as (label, stable decision, canary decision), which is what `decide` sees.
CELLS: list[Cell] = [(1, 1, 0), (0, 0, 1), (0, 0, 0), (0, 1, 0), (1, 0, 1)]
# How often v1 and v2 disagree on the holdout, averaged over the two directions (see `disagreement`).
BIG, SMALL = 0.025, 0.124
TRUE_GAIN = {
    "clearly_worse_like_v3": -0.0327,
    "just_unacceptable": -POLICY.margin,  # the hardest bad model: exactly on the line
    "same_quality": 0.0,
    "better_like_v2": 0.0261,
}
# How often the canary fails while stable answers. The policy accepts at most 1%.
FAILURE_RATES = {"fails_2_percent": 0.02, "just_unacceptable_1_percent": 0.01, "fails_0.1_percent": 0.001}
Array = Any


def cell_shares(mean_gain: float) -> Array:
    """Shares of the five possible gains. The disagreement rate is fixed, the balance sets the mean."""
    shift = mean_gain / 2
    big = max(BIG, abs(shift))
    down, up = big - shift, big + shift
    return np.array([down, SMALL, 1 - 2 * big - 2 * SMALL, SMALL, up])


def release(gains: Array, failed: Array, policy: Policy) -> tuple[str, int]:
    """Run one release through the shipped decision code. Both inputs are running totals, one row per look."""
    stage = entered = 0
    looks_per_window = policy.error_window // LOOK_EVERY
    for look, counts in enumerate(gains.tolist()):
        requests = (look + 1) * LOOK_EVERY
        in_stage = requests - entered
        share = policy.stages[stage]
        before = int(failed[look - looks_per_window]) if look >= looks_per_window else 0
        evidence = Evidence(
            cells=dict(zip(CELLS, counts, strict=True)),
            requests=requests,
            canary_only_failed=int(failed[look]),
            excess_errors=int(failed[look]) - before,
            stage_samples=in_stage * share // 100 if share else in_stage,
            stage_labels=in_stage,
        )
        decision = decide(policy, stage, evidence)
        if decision.action == "advance":
            stage, entered = stage + 1, requests
        elif decision.action != "hold":
            return decision.reason, decision.pairs
    return "inconclusive", sum(counts)


def releases(gains: Array, failed: Array | None = None, policy: Policy = POLICY) -> dict[str, float]:
    """Both inputs have the runs on their first axis."""
    failed = np.zeros(gains.shape[:2], dtype=int) if failed is None else failed
    ends = [release(*run, policy) for run in zip(gains, failed, strict=True)]
    reasons = [reason for reason, _ in ends]
    shares = {
        "promoted": reasons.count("quality_acceptable"),
        "rolled_back_worse": reasons.count("quality_worse"),
        "rolled_back_failures": reasons.count("errors") + reasons.count("unreliable"),
        "undecided": reasons.count("inconclusive"),
    }
    result = {name: round(count / len(ends), 4) for name, count in shares.items()}
    return result | {"median_labels": float(np.median([labels for _, labels in ends]))}


def ordinary_tests(counts: Array) -> dict[str, dict[str, float]]:
    """`counts` has shape (runs, looks, 5): how often each gain was seen up to each look."""
    pairs = counts.sum(axis=-1)
    mean = counts @ VALUES / pairs
    variance = counts @ VALUES**2 / pairs - mean**2
    z = (mean + POLICY.margin) / np.sqrt(np.maximum(variance, 1e-12) / pairs)
    return {
        "naive_peeking": first_result(z > Z_5_PERCENT, z < -Z_5_PERCENT, pairs),
        "one_look": first_result(z[:, -1:] > Z_5_PERCENT, z[:, -1:] < -Z_5_PERCENT, pairs[:, -1:]),
    }


def first_result(good: Array, bad: Array, pairs: Array) -> dict[str, float]:
    decided = good | bad
    ended = decided.any(axis=1)
    look = np.where(ended, decided.argmax(axis=1), decided.shape[1] - 1)
    run = np.arange(len(look))
    promoted = good[run, look] & ~bad[run, look]
    return {
        "promoted": round(float(promoted.mean()), 4),
        "rolled_back_worse": round(float(bad[run, look].mean()), 4),
        "undecided": round(float((~ended).mean()), 4),
        "median_labels": float(np.median(pairs[run, look])),
    }


def simulated_gains(mean: float, runs: int) -> Array:
    looks = POLICY.max_pairs // LOOK_EVERY
    rng = np.random.default_rng(SEED)
    return rng.multinomial(LOOK_EVERY, cell_shares(mean), size=(runs, looks)).cumsum(axis=1)


def peeking(runs: int) -> dict[str, dict[str, dict[str, float]]]:
    result = {}
    for name, mean in TRUE_GAIN.items():
        counts = simulated_gains(mean, runs)
        result[name] = {"ours": releases(counts), **ordinary_tests(counts)}
    return result


def failing_canaries(runs: int) -> dict[str, dict[str, dict[str, float]]]:
    """A canary with better decisions that sometimes gives no answer at all."""
    looks = POLICY.max_pairs // LOOK_EVERY
    # The second policy shows what the check over the whole release does alone.
    no_window = POLICY.model_copy(update={"max_excess_errors": 10**6})
    result = {}
    for name, rate in FAILURE_RATES.items():
        shares = [*(cell_shares(TRUE_GAIN["better_like_v2"]) * (1 - rate)), rate]
        seen = np.random.default_rng(SEED).multinomial(LOOK_EVERY, shares, size=(runs, looks)).cumsum(axis=1)
        gains, failed = seen[..., :5], seen[..., 5]
        result[name] = {
            "all_checks": releases(gains, failed),
            "without_the_error_window": releases(gains, failed, no_window),
        }
    return result


def real_gains(version: str) -> Array:
    """Cost saved by `version` compared with v1 on every holdout customer."""
    table = np.loadtxt(ROOT / "data/holdout.csv.gz", delimiter=",")
    rows, labels = table[:, :-1], table[:, -1].astype(int)
    losses = []
    for name in ("v1", version):
        model = load_model(ROOT / "models", name)
        decisions = (model.estimator.predict_proba(rows)[:, 1] > model.cutoff).astype(int)
        pairs = zip(labels, decisions, strict=True)
        losses.append(np.array([cost(label, choice, POLICY.false_alarm_cost) for label, choice in pairs]))
    return losses[0] - losses[1]


def replay(version: str, runs: int) -> dict[str, float]:
    """Feed the real holdout to the rule in many random orders."""
    rng = np.random.default_rng(SEED)
    one_hot = real_gains(version)[:, None] == VALUES
    looks = POLICY.max_pairs // LOOK_EVERY
    counts = np.stack(
        [
            rng.permutation(one_hot)[: POLICY.max_pairs]
            .reshape(looks, LOOK_EVERY, -1)
            .sum(axis=1)
            .cumsum(axis=0)
            for _ in range(runs)
        ]
    )
    return releases(counts)


def guardrail_false_alarms(runs: int, requests: int, bad_share: float, window: int, kind: str) -> float:
    """Share of releases stopped although canary and stable fail equally often, checked at every request.

    Failures are independent here. Real slow answers come in bursts, so real false alarms are more frequent.
    """
    rng = np.random.default_rng(SEED)
    canary, stable = (rng.random((runs, requests)) < bad_share for _ in range(2))
    total = np.pad(np.cumsum(canary.astype(int) - stable.astype(int), axis=1), ((0, 0), (window, 0)))
    worst = (total[:, window:] - total[:, :-window]).max(axis=1)
    seen: list[dict[str, Any]] = [{kind: int(excess)} for excess in worst]
    stopped = [decide(POLICY, 0, Evidence(**fields)).action == "rollback" for fields in seen]
    return round(float(np.mean(stopped)), 4)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path("out"))
    parser.add_argument("--runs", type=int, default=2000)
    args = parser.parse_args()
    requests = 5000
    result = {
        "settings": {
            "runs": args.runs,
            "alpha": POLICY.alpha,
            "margin": POLICY.margin,
            "max_extra_failure_rate": POLICY.max_extra_failure_rate,
            "max_labels": POLICY.max_pairs,
            "look_every": LOOK_EVERY,
            "seed": SEED,
        },
        "true_gain_per_decision": TRUE_GAIN,
        "peeking": peeking(args.runs),
        "failing_canary": failing_canaries(args.runs),
        "holdout_in_random_order": {v: {"runs": 1000, **replay(v, 1000)} for v in ("v2", "v3")},
        "guardrail_false_alarm_share": {
            "requests_per_release": requests,
            "errors_when_both_fail_0.5_percent": guardrail_false_alarms(
                1000, requests, 0.005, POLICY.error_window, "excess_errors"
            ),
            "latency_when_both_slow_5_percent": guardrail_false_alarms(
                1000, requests, 0.05, POLICY.latency_window, "excess_slow"
            ),
        },
    }
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "simulation.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
