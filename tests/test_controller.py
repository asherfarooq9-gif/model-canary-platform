import asyncio
from collections.abc import AsyncIterator

import httpx2
import pytest
from conftest import ADMIN_KEY
from pydantic import SecretStr
from sqlalchemy.exc import OperationalError

from canary.controller import Controller, create_app
from canary.loops import repeat
from canary.policy import Policy
from canary.settings import ControllerSettings
from canary.store import Comparison, Store

FAST = Policy(stages=(0, 50), min_stage_samples=20, min_stage_labels=20)


@pytest.fixture
def controller(store: Store) -> Controller:
    settings = ControllerSettings(
        database_url="unused",
        model_urls={"v1": "http://v1", "v2": "http://v2"},
        admin_api_key=SecretStr(ADMIN_KEY),
        metrics_port=0,
        tick_s=0.01,
    )
    return Controller(settings, store)


async def traffic(
    store: Store, stage: int, canary_decision: int | None, label: int, count: int = 400
) -> None:
    rollout = (await store.routing()).rollout
    assert rollout
    ids = [f"{stage}-{canary_decision}-{label}-{n}" for n in range(count)]
    await store.add_comparisons(
        [
            Comparison(
                i, rollout.id, stage, stage > 0, 1 - (canary_decision or 0), canary_decision, False, False
            )
            for i in ids
        ]
    )
    for prediction_id in ids:
        await store.add_label(prediction_id, label)


async def test_good_canary_ends_as_the_stable_version(controller: Controller, store: Store) -> None:
    rollout = await store.start_rollout("v2", FAST)
    await traffic(store, 0, canary_decision=1, label=1)
    await controller.tick()
    assert (await store.get(rollout.id)).stage == 1
    await controller.tick()
    assert (await store.get(rollout.id)).status == "running"  # the new stage has no users yet
    await traffic(store, 1, canary_decision=1, label=1)
    await controller.tick()
    assert (await store.routing()).stable == "v2"


async def test_bad_canary_is_rolled_back(controller: Controller, store: Store) -> None:
    rollout = await store.start_rollout("v2", FAST)
    await traffic(store, 0, canary_decision=0, label=1)
    await controller.tick()
    ended = await store.get(rollout.id)
    assert (ended.status, ended.reason) == ("rolled_back", "quality_worse")
    assert (await store.routing()).stable == "v1"


async def test_crashing_canary_is_rolled_back(controller: Controller, store: Store) -> None:
    rollout = await store.start_rollout("v2", FAST)
    await traffic(store, 0, canary_decision=None, label=1, count=6)
    await controller.tick()
    assert (await store.get(rollout.id)).reason == "errors"


async def test_idle_tick_still_sends_a_heartbeat(controller: Controller, store: Store) -> None:
    before = (await store.routing()).heartbeat
    await controller.tick()
    assert (await store.routing()).heartbeat == before + 1


async def test_loop_survives_a_database_outage(
    controller: Controller, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    working = store.routing

    async def broken() -> None:
        raise OperationalError("select", {}, Exception("database down"))

    monkeypatch.setattr(store, "routing", broken)
    stop = asyncio.Event()
    task = asyncio.create_task(repeat(controller.tick, 0.01, stop))
    await asyncio.sleep(0.05)
    monkeypatch.setattr(store, "routing", working)
    before = (await working()).heartbeat
    await asyncio.sleep(0.1)
    stop.set()
    await asyncio.wait_for(task, timeout=5)
    assert (await working()).heartbeat > before


@pytest.fixture
async def http(controller: Controller) -> AsyncIterator[httpx2.AsyncClient]:
    app = create_app(controller)
    async with app.router.lifespan_context(app):
        transport = httpx2.ASGITransport(app=app)
        headers = {"x-api-key": ADMIN_KEY}
        async with httpx2.AsyncClient(transport=transport, base_url="http://ctl", headers=headers) as client:
            yield client


async def test_http_rollout_life_cycle(http: httpx2.AsyncClient) -> None:
    started = await http.post("/v1/rollouts", json={"canary": "v2", "policy": {"stages": [10, 50]}})
    assert started.status_code == 201, started.text
    rollout = started.json()
    assert (rollout["status"], rollout["weight"]) == ("running", 10)
    assert (await http.post("/v1/rollouts", json={"canary": "v2"})).status_code == 409
    assert (await http.put("/v1/stable", json={"version": "v2"})).json()["stable"] == "v2"
    seen = (await http.get(f"/v1/rollouts/{rollout['id']}")).json()
    assert (seen["status"], seen["reason"]) == ("rolled_back", "operator")
    assert [event["action"] for event in seen["events"]] == ["start", "rollback"]
    status = (await http.get("/v1/status")).json()
    assert status == {"stable": "v2", "canary": None, "weight": 0, "rollout_id": None}


async def test_http_errors(http: httpx2.AsyncClient) -> None:
    assert (await http.post("/v1/rollouts", json={"canary": "v9"})).status_code == 422
    assert (await http.put("/v1/stable", json={"version": "v9"})).status_code == 422
    assert (await http.post("/v1/rollouts", json={"canary": "v2", "policy": {"alpha": 2}})).status_code == 422
    assert (await http.get("/v1/rollouts/nope")).status_code == 404
    for method, path in (("POST", "/v1/rollouts"), ("GET", "/v1/status"), ("PUT", "/v1/stable")):
        assert (await http.request(method, path, headers={"x-api-key": "wrong"})).status_code == 401


async def test_http_says_503_when_the_database_is_down(
    http: httpx2.AsyncClient, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def dead(*_: object) -> None:
        raise OperationalError("select", {}, Exception("password=secret"))

    for name in ("routing", "get", "start_rollout", "force_stable"):
        monkeypatch.setattr(store, name, dead)
    for method, path, body in (
        ("GET", "/v1/status", None),
        ("GET", "/v1/rollouts/x", None),
        ("POST", "/v1/rollouts", {"canary": "v2"}),
        ("PUT", "/v1/stable", {"version": "v2"}),
    ):
        reply = await http.request(method, path, json=body)
        assert (reply.status_code, reply.headers["retry-after"]) == (503, "1"), path
        assert "secret" not in reply.text


async def test_not_ready_before_the_first_round(
    controller: Controller, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def dead() -> None:
        raise ConnectionRefusedError

    monkeypatch.setattr(controller.store, "routing", dead)
    app = create_app(controller)
    transport = httpx2.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=transport, base_url="http://ctl") as client,
    ):
        await asyncio.sleep(0.1)
        assert (await client.get("/readyz")).status_code == 503


async def test_health_reports_a_stuck_loop(controller: Controller) -> None:
    app = create_app(controller)
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://ctl") as client:
        controller.last_loop -= 1000
        assert (await client.get("/healthz")).status_code == 503
        async with app.router.lifespan_context(app):
            await asyncio.sleep(0.5)
            assert (await client.get("/healthz")).status_code == 200
            assert (await client.get("/readyz")).status_code == 200
