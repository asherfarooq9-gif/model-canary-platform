import json
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import simulate  # noqa: E402


@pytest.fixture(scope="module")
def result() -> dict[str, dict[str, dict[str, float]]]:
    return simulate.peeking(runs=400)


def test_our_rule_keeps_its_promise_at_the_worst_case(result: dict) -> None:
    assert result["just_unacceptable"]["ours"]["promoted"] <= simulate.POLICY.alpha + 0.03


def test_control_the_naive_rule_breaks_it(result: dict) -> None:
    assert result["just_unacceptable"]["naive_peeking"]["promoted"] > 0.2


def test_a_better_model_still_gets_through(result: dict) -> None:
    assert result["better_like_v2"]["ours"]["promoted"] > 0.95


def test_simulated_gains_have_the_mean_they_claim() -> None:
    for name, mean in simulate.TRUE_GAIN.items():
        assert simulate.VALUES @ simulate.cell_shares(mean) == pytest.approx(mean), name


def test_replay_uses_real_predictions_of_the_shipped_models() -> None:
    gains = simulate.real_gains("v2")
    offline = json.loads((ROOT / "reports/offline.json").read_text())["models"]
    expected = offline["v1"]["cost_per_decision"] - offline["v2"]["cost_per_decision"]
    assert np.mean(gains) == pytest.approx(expected, abs=2e-4)
