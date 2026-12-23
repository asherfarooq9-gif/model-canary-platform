"""The README may only contain numbers that are in the committed reports."""

import json
import re
from pathlib import Path
from typing import Any

import pytest

from canary.policy import Policy

ROOT = Path(__file__).parents[1]
README = (ROOT / "README.md").read_text(encoding="utf-8")


def load(name: str) -> dict[str, Any]:
    return json.loads((ROOT / "reports" / f"{name}.json").read_text())


def test_release_table_matches_the_kind_report() -> None:
    kind = load("kind")
    for name in ("good_model", "bad_model", "canary_crash"):
        release = kind["scenarios"][name]
        labels = "not needed" if name == "canary_crash" else release["steps"][-1]["pairs"]
        failed, total = release["failed_user_requests"], release["user_requests"]
        assert f"| {release['seconds_to_decision']} | {labels} | {failed} of {total} |" in README
    crash = kind["scenarios"]["canary_crash"]
    assert f"{crash['served_by_until_settled']['fallback']} users got the stable answer" in README
    good_p95, crash_p95 = (kind["scenarios"][n]["latency_ms"]["p95"] for n in ("good_model", "canary_crash"))
    assert f"{crash_p95} ms, against {good_p95} ms" in README


def test_committed_proofs_passed_and_the_control_failed_as_described() -> None:
    assert all(load("kind")["claims"].values())
    assert all(load("kind-second-run")["claims"].values())
    control = load("kind-control")
    broken = {claim for claim, holds in control["claims"].items() if not holds}
    assert broken == {"bad_model_rolled_back", "canary_crash_hidden_from_users"}
    assert f"{control['scenarios']['canary_crash']['failed_user_requests']} user requests fail" in README


@pytest.mark.parametrize("version", ["v1", "v2", "v3"])
def test_model_table_matches_the_offline_report(version: str) -> None:
    model = load("offline")["models"][version]
    row = rf"\| {version}, [^|]+\| {model['cost_per_decision']} \| {model['accuracy']} \|"
    assert re.search(row, README)


def test_simulation_numbers_match_the_report() -> None:
    peeking = load("simulation")["peeking"]
    for rule in ("ours", "naive_peeking", "one_look"):
        assert f"| {peeking['just_unacceptable'][rule]['promoted'] * 100:.2f}% |" in README
    same, better = peeking["same_quality"]["ours"], peeking["better_like_v2"]["ours"]
    assert f"{same['promoted'] * 100:.2f}% of releases and needs {same['median_labels']:.0f}" in README
    assert f"as v2 needs {better['median_labels']:.0f}" in README


def test_documented_defaults_are_the_real_ones() -> None:
    policy = Policy()
    assert f"more than {policy.max_excess_errors} extra failures" in README
    assert f"last {policy.error_window} requests" in README
    slow = f"more than {policy.max_excess_slow} extra answers slower than {policy.slow_ms:.0f} ms"
    assert f"{slow}, last {policy.latency_window} requests" in README
    assert f"no proof after {policy.max_pairs:,} labels or {policy.max_duration_s / 60:.0f} minutes" in README


@pytest.mark.parametrize("page", ["README.md", "docs/INTERVIEW.md"])
def test_files_and_tests_named_in_the_docs_exist(page: str) -> None:
    text = (ROOT / page).read_text(encoding="utf-8")
    links = re.findall(r"\]\((?!http)([^)#]+)\)", text)
    paths = re.findall(r"`((?:src|scripts|deploy|reports|tests)/[\w./-]+)`", text)
    for path in links + paths:
        assert (ROOT / page).parent.joinpath(path).exists() or (ROOT / path).exists(), path
    code = "".join(file.read_text(encoding="utf-8") for file in (ROOT / "tests").glob("test_*.py"))
    for name in re.findall(r"`(test_\w+)`", text):
        assert f"def {name}(" in code, name
