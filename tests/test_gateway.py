import asyncio
import json
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx2
import pytest
from conftest import FEATURES, FEEDBACK_KEY, USER_KEY
from pydantic import SecretStr, ValidationError
from sqlalchemy.exc import OperationalError

from canary.gateway import Gateway, create_app
from canary.loops import repeat
from canary.policy import Policy
from canary.settings import GatewaySettings
from canary.store import Comparison, Store

OUTCOMES = {"x-api-key": FEEDBACK_KEY}
SHADOW = Policy(stages=(0, 10))
CANARY = Policy(stages=(99,))  # nearly every user is on the canary


class FakeModels:
    """Stands in for the model servers. `broken` maps a version to how it misbehaves."""

    def __init__(self) -> None:
        self.broken: dict[str, str] = {}
        self.calls: list[str] = []

    async def __call__(self, request: httpx2.Request) -> httpx2.Response:
        version = request.url.host
        self.calls.append(version)
        fault = self.broken.get(version)
        if fault == "once":
            del self.broken[version]
        if fault in {"down", "once"}:
            raise httpx2.ConnectError("refused")
        if fault == "500":
            return httpx2.Response(500)
        if fault == "garbage":
            return httpx2.Response(200, text="<html>")
        if fault == "hangs":
            await asyncio.sleep(5)
        decision = 0 if version == "v1" else 1
        return httpx2.Response(200, json={"model_version": version, "decision": decision, "probability": 0.5})


@pytest.fixture
def models() -> FakeModels:
    return FakeModels()


Build = Callable[..., Gateway]


@pytest.fixture
async def build(store: Store, models: FakeModels) -> AsyncIterator[Build]:
    clients = []

    def make(**overrides: Any) -> Gateway:
        defaults = {
            "database_url": "unused",
            "model_urls": {"v1": "http://v1", "v2": "http://v2"},
            "user_api_key": SecretStr(USER_KEY),
            "feedback_api_key": SecretStr(FEEDBACK_KEY),
            "metrics_port": 0,
            "model_timeout_s": 0.2,
        }
        settings = GatewaySettings(**(defaults | overrides))
        client = httpx2.AsyncClient(transport=httpx2.MockTransport(models))
        clients.append(client)
        return Gateway(settings, store, client)

    yield make
    for client in clients:
        await client.aclose()


async def saved(gateway: Gateway, monkeypatch: pytest.MonkeyPatch) -> list[Comparison]:
    rows: list[Comparison] = []

    async def capture(batch: list[Comparison]) -> None:
        rows.extend(batch)

    monkeypatch.setattr(gateway.store, "add_comparisons", capture)
    await gateway.drain()
    return rows


async def test_without_a_rollout_only_stable_is_called(build: Build, models: FakeModels) -> None:
    gateway = build()
    await gateway.refresh()
    answer = await gateway.predict("u1", FEATURES)
    assert (answer.model_version, answer.served_by, models.calls) == ("v1", "stable", ["v1"])


async def test_shadow_users_get_stable_while_both_answers_are_saved(
    build: Build, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    rollout = await store.start_rollout("v2", SHADOW)
    gateway = build()
    await gateway.refresh()
    answer = await gateway.predict("u1", FEATURES)
    assert answer.model_version == "v1"
    assert await saved(gateway, monkeypatch) == [
        Comparison(answer.prediction_id, rollout.id, 0, False, 0, 1, False, False)
    ]


async def test_shadow_canary_that_hangs_does_not_slow_the_user(
    build: Build, store: Store, models: FakeModels
) -> None:
    await store.start_rollout("v2", SHADOW)
    models.broken["v2"] = "hangs"
    gateway = build()
    await gateway.refresh()
    await asyncio.wait_for(gateway.predict("u1", FEATURES), timeout=0.15)
    await gateway.drain()


@pytest.mark.parametrize("fault", ["down", "500", "garbage", "hangs"])
async def test_canary_user_gets_the_stable_answer_when_the_canary_fails(
    build: Build, store: Store, models: FakeModels, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    await store.start_rollout("v2", CANARY)
    models.broken["v2"] = fault
    gateway = build()
    await gateway.refresh()
    answer = await gateway.predict("u1", FEATURES)
    assert (answer.model_version, answer.served_by) == ("v1", "fallback")
    (row,) = await saved(gateway, monkeypatch)
    assert row.canary_decision is None
    assert row.served_canary


async def test_control_without_fallback_the_same_failure_reaches_the_user(
    build: Build, store: Store, models: FakeModels
) -> None:
    await store.start_rollout("v2", CANARY)
    models.broken["v2"] = "down"
    gateway = build(canary_fallback_enabled=False)
    await gateway.refresh()
    assert await gateway.predict("u1", FEATURES) is None
    await gateway.drain()


async def test_healthy_canary_serves_its_users(build: Build, store: Store) -> None:
    await store.start_rollout("v2", CANARY)
    gateway = build()
    await gateway.refresh()
    answer = await gateway.predict("u1", FEATURES)
    assert (answer.model_version, answer.served_by) == ("v2", "canary")
    await gateway.drain()


async def test_stable_is_retried_once(build: Build, models: FakeModels) -> None:
    gateway = build()
    await gateway.refresh()
    models.broken["v1"] = "once"
    assert await gateway.predict("u1", FEATURES) is not None
    models.broken["v1"] = "down"
    assert await gateway.predict("u1", FEATURES) is None


async def test_canary_is_dropped_when_nobody_is_watching_it(
    build: Build, store: Store, models: FakeModels
) -> None:
    await store.start_rollout("v2", CANARY)
    gateway = build(stale_after_s=0.05)
    await gateway.refresh()
    await asyncio.sleep(0.1)
    await gateway.refresh()  # the database answers, but the controller's heartbeat stands still
    assert (await gateway.predict("u1", FEATURES)).served_by == "stable"
    assert models.calls == ["v1"]
    await store.beat()
    await gateway.refresh()
    assert (await gateway.predict("u1", FEATURES)).served_by == "canary"
    await gateway.drain()


async def test_shadow_calls_are_skipped_when_too_many_are_waiting(
    build: Build, store: Store, models: FakeModels
) -> None:
    rollout = await store.start_rollout("v2", SHADOW)
    models.broken["v2"] = "hangs"
    gateway = build(max_background=1)
    await gateway.refresh()
    for _ in range(3):
        assert await gateway.predict("u1", FEATURES) is not None
    assert models.calls.count("v2") == 1
    await gateway.drain()
    assert (await store.evidence(rollout)).lost == 2  # the controller must know what it cannot see


async def test_evidence_is_kept_while_the_database_is_down(
    build: Build, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    rollout = await store.start_rollout("v2", SHADOW)
    gateway = build()
    await gateway.refresh()
    working = store.add_comparisons
    failures = iter([True, True, False])

    async def flaky(rows: list[Comparison]) -> None:
        if next(failures):
            raise OperationalError("insert", {}, Exception("database down"))
        await working(rows)

    monkeypatch.setattr(store, "add_comparisons", flaky)
    await gateway.predict("u1", FEATURES)
    await gateway.drain()
    assert (await store.evidence(rollout)).stage_samples == 1


async def test_shutdown_gives_up_on_a_dead_database_instead_of_hanging(
    build: Build, store: Store, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    await store.start_rollout("v2", SHADOW)
    gateway = build()
    await gateway.refresh()

    async def dead(rows: list[Comparison]) -> None:
        raise ConnectionRefusedError

    monkeypatch.setattr(store, "add_comparisons", dead)
    await gateway.predict("u1", FEATURES)
    await asyncio.wait_for(gateway.drain(), timeout=5)
    assert "evidence lost at shutdown" in caplog.text


async def test_background_loop_outlives_a_database_outage(
    build: Build, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = build()
    working = store.routing

    async def dead() -> None:
        raise ConnectionRefusedError

    monkeypatch.setattr(store, "routing", dead)
    stop = asyncio.Event()
    loop = asyncio.create_task(repeat(gateway.refresh, 0.01, stop))
    await asyncio.sleep(0.05)
    assert not gateway.is_ready
    monkeypatch.setattr(store, "routing", working)
    await asyncio.sleep(0.1)
    stop.set()
    await asyncio.wait_for(loop, timeout=5)
    assert gateway.is_ready


async def test_label_is_not_lost_silently_when_the_database_is_down(
    http: httpx2.AsyncClient, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def dead(prediction_id: str, label: int) -> bool:
        raise ConnectionRefusedError

    monkeypatch.setattr(store, "add_label", dead)
    reply = await http.post("/v1/feedback", json={"prediction_id": "0" * 32, "label": 1}, headers=OUTCOMES)
    assert (reply.status_code, reply.headers["retry-after"]) == (503, "1")


async def test_a_full_queue_drops_evidence_and_not_requests(
    build: Build, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    rollout = await store.start_rollout("v2", SHADOW)
    gateway = build(max_queue=1)
    await gateway.refresh()
    for _ in range(3):
        assert await gateway.predict("u1", FEATURES) is not None
    assert len(await saved(gateway, monkeypatch)) == 1
    assert (await store.evidence(rollout)).lost == 2


async def test_the_count_of_losses_survives_a_database_error(
    build: Build, store: Store, models: FakeModels, monkeypatch: pytest.MonkeyPatch
) -> None:
    rollout = await store.start_rollout("v2", SHADOW)
    gateway = build(max_background=1)
    await gateway.refresh()
    models.broken["v2"] = "hangs"
    for _ in range(2):
        await gateway.predict("u1", FEATURES)
    working = store.add_losses

    async def dead(lost: dict[str, int]) -> None:
        monkeypatch.setattr(store, "add_losses", working)
        raise ConnectionRefusedError

    monkeypatch.setattr(store, "add_losses", dead)
    await gateway.drain()
    assert (await store.evidence(rollout)).lost == 1


@pytest.fixture
async def http(build: Build) -> AsyncIterator[httpx2.AsyncClient]:
    app = create_app(build())
    async with app.router.lifespan_context(app):
        transport = httpx2.ASGITransport(app=app)
        headers = {"x-api-key": USER_KEY}
        async with httpx2.AsyncClient(
            transport=transport, base_url="http://gateway", headers=headers
        ) as client:
            yield client


async def test_http_prediction_then_label(http: httpx2.AsyncClient) -> None:
    reply = await http.post("/v1/predict", json={"user_id": "u1", "features": FEATURES})
    assert reply.status_code == 200, reply.text
    feedback = {"prediction_id": reply.json()["prediction_id"], "label": 1}
    assert (await http.post("/v1/feedback", json=feedback, headers=OUTCOMES)).json() == {"recorded": True}
    assert (await http.post("/v1/feedback", json=feedback, headers=OUTCOMES)).json() == {"recorded": False}


async def test_a_prediction_client_cannot_label_its_own_requests(http: httpx2.AsyncClient) -> None:
    body = {"prediction_id": "0" * 32, "label": 1}
    assert (await http.post("/v1/feedback", json=body)).status_code == 401
    prediction = {"user_id": "u1", "features": FEATURES}
    assert (await http.post("/v1/predict", json=prediction, headers=OUTCOMES)).status_code == 401


def test_one_key_for_both_jobs_is_refused_at_startup(build: Build) -> None:
    with pytest.raises(ValidationError, match="must differ"):
        build(feedback_api_key=SecretStr(USER_KEY))


async def test_http_needs_the_right_key(http: httpx2.AsyncClient) -> None:
    for path in ("/v1/predict", "/v1/feedback"):
        reply = await http.post(path, json={}, headers={"x-api-key": "wrong"})
        assert reply.status_code == 401


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/v1/predict", {"user_id": "", "features": FEATURES}),
        ("/v1/predict", {"user_id": "u1", "features": {}}),
        ("/v1/feedback", {"prediction_id": "not-an-id", "label": 1}),
        ("/v1/feedback", {"prediction_id": "0" * 32, "label": 2}),
    ],
)
async def test_http_rejects_bad_input(http: httpx2.AsyncClient, path: str, body: dict[str, Any]) -> None:
    headers = OUTCOMES if path == "/v1/feedback" else {}
    assert (await http.post(path, content=json.dumps(body), headers=headers)).status_code == 422


async def test_http_says_503_when_no_model_can_answer(http: httpx2.AsyncClient, models: FakeModels) -> None:
    models.broken["v1"] = "down"
    reply = await http.post("/v1/predict", json={"user_id": "u1", "features": FEATURES})
    assert (reply.status_code, reply.headers["retry-after"]) == (503, "1")


async def test_not_ready_until_the_routing_is_known(build: Build) -> None:
    app = create_app(build())
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://gateway") as client:
        assert (await client.get("/readyz")).status_code == 503
        async with app.router.lifespan_context(app):
            assert (await client.get("/readyz")).status_code == 200
            assert (await client.get("/healthz")).status_code == 200


async def test_neither_model_is_always_asked_first(build: Build, store: Store, models: FakeModels) -> None:
    """The second call waits a little longer on a busy gateway, which would make the canary look slow."""
    await store.start_rollout("v2", SHADOW)
    gateway = build()
    await gateway.refresh()
    first_asked = set()
    for number in range(40):
        models.calls.clear()
        await gateway.predict(f"user-{number}", FEATURES)
        first_asked.add(models.calls[0])
        await gateway.drain()
    assert first_asked == {"v1", "v2"}
