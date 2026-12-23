"""Anytime-valid evidence about an average, from counts alone.

Think of a gambler who starts with 1 coin and bets that the true mean is above `null_mean`. If the null is
true, the bets are fair or losing, so by Ville's inequality the chance that the coins EVER reach 1/alpha is at
most alpha, no matter how often anybody looks. That is why the controller may check after every tick.

The bet size is unknown in advance, so the coins are split over a fixed grid of sizes. Every bet size is fixed
before any data is seen, so the total depends only on how many times each value occurred, not on their order.
The controller can therefore recompute the evidence from a `GROUP BY` and keeps no state of its own.
"""

import numpy as np
from numpy.typing import NDArray

LOWEST = -1.0
BET_FRACTIONS = np.geomspace(0.02, 0.9, 10)


def log_e_value(
    values: NDArray[np.float64], counts: NDArray[np.int64], null_mean: float
) -> NDArray[np.float64]:
    """Log evidence against "mean <= null_mean", for values in [-1, 1]. `counts` lines up on its last axis."""
    if np.any(np.abs(values) > 1):
        raise ValueError("values must lie between -1 and 1")
    bets = BET_FRACTIONS / (null_mean - LOWEST)  # below the size at which one loss would cost everything
    log_growth = np.log1p(np.outer(values - null_mean, bets))
    log_wealth = counts @ log_growth
    peak = log_wealth.max(axis=-1, keepdims=True)
    mixture = np.log(np.exp(log_wealth - peak).mean(axis=-1)) + peak[..., 0]
    return np.asarray(mixture, dtype=np.float64)
