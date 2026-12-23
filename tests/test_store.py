import asyncio
import os
from collections.abc import AsyncIterator

import pytest

from canary.policy import Decision, Evidence, Policy
from canary.store import Comparison, RolloutConflict, Store

POLICY = Policy(stages=(0, 10), error_window=10, latency_window=20)
ADVANCE = Decision("advance", "stage_healthy", 0, 0.0, 0.0, 0.0)
PROMOTE = Decision("promote", "quality_acceptable", 0, 0.0, 0.0, 0.0)
ROLLBACK = Decision("rollback", "errors", 0, 0.0, 0.0, 0.0)


def row(rollout_id: str, number: int, **change: object) -> Comparison:
    base = Comparison(f"{rollout_id}-{number}", rollout_id, 0, False, 0, 1, False, False)
    return Comparison(**{**base.__dict__, **change})  # type: ignore[arg-type]


async def test_labels_may_arrive_before_or_after_the_prediction(store: Store) -> None:
    rollout = await store.start_rollout("v2", POLICY)
    assert await store.add_label(f"{rollout.id}-1", 1)
    await store.add_comparisons([row(rollout.id, 1), row(rollout.id, 2), row(rollout.id, 3)])
    assert await store.add_label(f"{rollout.id}-2", 0)
    evidence = await store.evidence(rollout)
    assert evidence.cells == {(1, 0, 1): 1, (0, 0, 1): 1}
    assert evidence.stage_samples == 3


async def test_repeats_do_not_count_twice(store: Store) -> None:
    rollout = await store.start_rollout("v2", POLICY)
    await store.add_comparisons([row(rollout.id, 1)])
    await store.add_comparisons([row(rollout.id, 1), row(rollout.id, 2)])
    assert await store.add_label(f"{rollout.id}-1", 1)
    assert not await store.add_label(f"{rollout.id}-1", 0)
    evidence = await store.evidence(rollout)
    assert evidence.stage_samples == 2
    assert evidence.cells == {(1, 0, 1): 1}


async def test_labels_of_an_earlier_stage_do_not_count_for_the_next(store: Store) -> None:
    rollout = await store.start_rollout("v2", POLICY)
    await store.add_comparisons(
        [row(rollout.id, 1), row(rollout.id, 2, stage=1), row(rollout.id, 3, stage=1)]
    )
    for number in (1, 2):
        await store.add_label(f"{rollout.id}-{number}", 1)
    assert await store.apply(rollout, ADVANCE)
    evidence = await store.evidence(await store.get(rollout.id))
    assert (evidence.requests, evidence.stage_labels, evidence.cells) == (3, 1, {(1, 0, 1): 2})


async def test_lost_comparisons_are_added_up(store: Store) -> None:
    rollout = await store.start_rollout("v2", POLICY)
    await store.add_losses({rollout.id: 2})
    await store.add_losses({rollout.id: 3})
    assert (await store.evidence(rollout)).lost == 5


async def test_failed_answers_count_as_errors_not_quality(store: Store) -> None:
    rollout = await store.start_rollout("v2", POLICY)
    rows = [row(rollout.id, n, canary_decision=None) for n in range(3)]
    rows += [row(rollout.id, 3, stable_decision=None), row(rollout.id, 4, canary_slow=True)]
    await store.add_comparisons(rows)
    for number in range(5):
        await store.add_label(f"{rollout.id}-{number}", 1)
    evidence = await store.evidence(rollout)
    assert (evidence.excess_errors, evidence.excess_slow) == (2, 1)
    assert (evidence.requests, evidence.canary_only_failed, evidence.stable_only_failed) == (5, 3, 1)
    assert evidence.cells == {(1, 0, 1): 1}


async def test_latency_is_judged_over_a_longer_window_than_errors(store: Store) -> None:
    """A pause of a second or two makes many requests in a row slow. That alone must not end a release."""
    rollout = await store.start_rollout("v2", POLICY)
    await store.add_comparisons([row(rollout.id, n, canary_slow=True) for n in range(5)])
    await store.add_comparisons([row(rollout.id, n) for n in range(5, 20)])
    assert (await store.evidence(rollout)).excess_slow == 5
    await store.add_comparisons([row(rollout.id, n) for n in range(20, 25)])
    assert (await store.evidence(rollout)).excess_slow == 0


async def test_guardrail_only_looks_at_the_latest_requests(store: Store) -> None:
    rollout = await store.start_rollout("v2", POLICY)
    await store.add_comparisons([row(rollout.id, n, canary_decision=None) for n in range(5)])
    await store.add_comparisons([row(rollout.id, n) for n in range(5, 15)])
    assert (await store.evidence(rollout)).excess_errors == 0


async def test_a_served_stage_counts_only_users_who_got_the_canary(store: Store) -> None:
    rollout = await store.start_rollout("v2", POLICY)
    assert await store.apply(rollout, ADVANCE)
    rollout = await store.get(rollout.id)
    await store.add_comparisons(
        [row(rollout.id, 1, stage=1), row(rollout.id, 2, stage=1, served_canary=True), row(rollout.id, 3)]
    )
    assert (await store.evidence(rollout)).stage_samples == 1


async def test_promotion_switches_the_stable_version(store: Store) -> None:
    rollout = await store.start_rollout("v2", POLICY)
    assert (await store.routing()).canary == "v2"
    assert await store.apply(rollout, PROMOTE)
    routing = await store.routing()
    assert (routing.stable, routing.canary, routing.weight) == ("v2", None, 0)
    assert (await store.get(rollout.id)).status == "promoted"


async def test_rollback_keeps_the_stable_version(store: Store) -> None:
    rollout = await store.start_rollout("v2", POLICY)
    assert await store.apply(rollout, ROLLBACK)
    routing = await store.routing()
    assert (routing.stable, routing.canary) == ("v1", None)
    assert [event["action"] for event in await store.events(rollout.id)] == ["start", "rollback"]


async def test_second_controller_with_an_old_view_changes_nothing(store: Store) -> None:
    rollout = await store.start_rollout("v2", POLICY)
    assert await store.apply(rollout, ROLLBACK)
    assert not await store.apply(rollout, PROMOTE)
    assert (await store.routing()).stable == "v1"


async def test_only_one_rollout_runs_at_a_time(store: Store) -> None:
    results = await asyncio.gather(
        store.start_rollout("v2", POLICY), store.start_rollout("v3", POLICY), return_exceptions=True
    )
    assert sum(isinstance(result, RolloutConflict) for result in results) == 1


async def test_canary_must_differ_from_stable(store: Store) -> None:
    with pytest.raises(RolloutConflict, match="already stable"):
        await store.start_rollout("v1", POLICY)


async def test_operator_can_force_a_version_which_ends_the_rollout(store: Store) -> None:
    rollout = await store.start_rollout("v2", POLICY)
    await store.force_stable("v3")
    assert (await store.routing()).stable == "v3"
    ended = await store.get(rollout.id)
    assert (ended.status, ended.reason) == ("rolled_back", "operator")


async def test_schema_creation_can_repeat_without_resetting_the_version(store: Store) -> None:
    await store.force_stable("v2")
    await store.create_schema(initial_stable="v1")
    assert (await store.routing()).stable == "v2"


async def test_heartbeat_changes_every_time(store: Store) -> None:
    before = (await store.routing()).heartbeat
    await store.beat()
    assert (await store.routing()).heartbeat == before + 1


@pytest.fixture
async def postgres() -> AsyncIterator[Store]:
    store = Store(os.environ["TEST_DATABASE_URL"])
    await store.create_schema(initial_stable="v1")
    await store.force_stable("v1")
    yield store
    await store.close()


@pytest.mark.integration
async def test_same_rules_hold_on_postgres(postgres: Store) -> None:
    await test_labels_may_arrive_before_or_after_the_prediction(postgres)
    for check in (
        test_repeats_do_not_count_twice,
        test_failed_answers_count_as_errors_not_quality,
        test_labels_of_an_earlier_stage_do_not_count_for_the_next,
        test_lost_comparisons_are_added_up,
        test_guardrail_only_looks_at_the_latest_requests,
        test_a_served_stage_counts_only_users_who_got_the_canary,
        test_promotion_switches_the_stable_version,
        test_rollback_keeps_the_stable_version,
        test_second_controller_with_an_old_view_changes_nothing,
        test_only_one_rollout_runs_at_a_time,
        test_operator_can_force_a_version_which_ends_the_rollout,
        test_heartbeat_changes_every_time,
    ):
        await postgres.force_stable("v1")
        await check(postgres)


async def test_empty_evidence_for_a_new_rollout(store: Store) -> None:
    rollout = await store.start_rollout("v2", POLICY)
    evidence = await store.evidence(rollout)
    assert Evidence(age_s=evidence.age_s) == evidence
    assert 0 <= evidence.age_s < 60
