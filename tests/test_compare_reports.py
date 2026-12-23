import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
from compare_reports import differences


def test_small_numeric_noise_is_accepted() -> None:
    assert differences({"a": {"b": 0.5}}, {"a": {"b": 0.5005}}) == []


def test_changed_numbers_text_and_keys_are_reported() -> None:
    committed = {"rate": 0.02, "labels": 500, "name": "x", "gone": 1}
    fresh = {"rate": 0.05, "labels": 600, "name": "y", "new": 1}
    assert [line.split(":")[0] for line in differences(committed, fresh)] == [
        "gone", "labels", "name", "new", "rate",
    ]  # fmt: skip
