import math

import numpy as np
import pytest

from canary.stats import log_e_value


def e(values: list[float], counts: list[int], null_mean: float) -> float:
    return float(log_e_value(np.array(values), np.array(counts), null_mean))


def test_no_data_is_no_evidence() -> None:
    assert e([-1, 0, 1], [0, 0, 0], 0.0) == pytest.approx(0.0)


def test_evidence_grows_when_the_mean_is_above_the_null_and_shrinks_below_it() -> None:
    assert e([-1, 1], [40, 160], 0.0) > math.log(1000)
    assert e([-1, 1], [160, 40], 0.0) < 0


def test_expected_e_value_under_the_null_is_exactly_one() -> None:
    # One draw, P(+1) = P(-1) = 1/2, null mean 0: the average wealth must stay 1 (a fair bet).
    wealth = [math.exp(e([-1, 1], counts, 0.0)) for counts in ([1, 0], [0, 1])]
    assert sum(wealth) / 2 == pytest.approx(1.0)


def test_a_total_loss_never_gives_nan() -> None:
    assert math.isfinite(e([-1.0], [100_000], 0.01))


def test_many_rollouts_can_be_scored_at_once() -> None:
    values = np.array([-1.0, 0.0, 1.0])
    counts = np.array([[[1, 2, 3], [4, 5, 6]]])
    batch = log_e_value(values, counts, 0.1)
    assert batch.shape == (1, 2)
    assert batch[0, 1] == pytest.approx(e([-1, 0, 1], [4, 5, 6], 0.1))


def test_values_outside_the_bound_are_rejected() -> None:
    with pytest.raises(ValueError, match="between -1 and 1"):
        e([1.5], [1], 0.0)
