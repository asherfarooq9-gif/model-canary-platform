"""Watches the running rollout and moves it: advance, promote or roll back. Also the operator API.

Start with: uvicorn --factory canary.controller:from_env
"""

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from typing import Any

from fastapi import Depends, FastAPI, HTTPException
from prometheus_client import Counter, Gauge
from pydantic import BaseModel, ConfigDict

from canary.policy import Policy, decide
from canary.settings import ControllerSettings
from canary.store import DATABASE_ERRORS, Rollout, RolloutConflict, Store
from canary.web import BodyLimit, metrics_server, require_key, setup_logging

log = logging.getLogger("controller")

ACTIONS = Counter("controller_actions_total", "Release actions taken", ["action", "reason"])
EVIDENCE = Gauge("controller_log_evidence", "Log e-value of the running rollout", ["claim"])
PAIRS = Gauge("controller_labelled_pairs", "Labelled requests scored by both models")
LAST_TICK = Gauge("controller_last_success_timestamp_seconds", "When a tick last succeeded")

STUCK_AFTER_S = 60.0


class StartRollout(BaseModel):
    model_config = ConfigDict(extra="forbid")
    canary: str
    policy: Policy = Policy()


class SetStable(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: str


class Controller:
    def __init__(self, settings: ControllerSettings, store: Store) -> None:
        self.settings = settings
        self.store = store
        self.last_loop = time.monotonic()

    async def tick(self) -> None:
        rollout = (await self.store.routing()).rollout
        if rollout:
            await self._judge(rollout)
        await self.store.beat()
        LAST_TICK.set_to_current_time()

    async def _judge(self, rollout: Rollout) -> None:
        decision = decide(rollout.policy, rollout.stage, await self.store.evidence(rollout))
        EVIDENCE.labels("acceptable").set(decision.e_acceptable)
        EVIDENCE.labels("worse").set(decision.e_worse)
        PAIRS.set(decision.pairs)
        if decision.action == "hold" or not await self.store.apply(rollout, decision):
            return
        ACTIONS.labels(decision.action, decision.reason).inc()
        fields = {"rollout": rollout.id, "canary": rollout.canary_version, **asdict(decision)}
        log.info("release action", extra={"fields": fields})

    async def run(self) -> None:
        """Repeat forever. A failed tick sends no heartbeat, so gateways drop the canary."""
        while True:
            self.last_loop = time.monotonic()
            try:
                await self.tick()
            except DATABASE_ERRORS as error:
                fields = {"error": type(error).__name__}
                log.warning("tick failed, will retry", extra={"fields": fields})
            await asyncio.sleep(self.settings.tick_s)

    async def prepare(self) -> None:
        """Create the tables, waiting for a database that is still starting."""
        while True:
            try:
                return await self.store.create_schema(self.settings.initial_stable)
            except DATABASE_ERRORS as error:
                log.warning("waiting for the database", extra={"fields": {"error": type(error).__name__}})
                await asyncio.sleep(self.settings.tick_s)


def _describe(rollout: Rollout) -> dict[str, Any]:
    return asdict(rollout) | {"policy": rollout.policy.model_dump(), "weight": rollout.weight}


def create_app(controller: Controller) -> FastAPI:
    settings, store = controller.settings, controller.store

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        with metrics_server(settings.metrics_port):
            await asyncio.wait_for(controller.prepare(), timeout=STUCK_AFTER_S)
            app.state.is_ready = True
            loop = asyncio.create_task(controller.run())
            yield
            loop.cancel()
            await asyncio.gather(loop, return_exceptions=True)

    app = FastAPI(title="canary-controller", lifespan=lifespan)
    app.add_middleware(BodyLimit)
    app.state.is_ready = False
    needs_key = [Depends(require_key(settings.admin_api_key))]

    def known(version: str) -> str:
        if version not in settings.model_urls:
            raise HTTPException(422, f"unknown model version, choose from {sorted(settings.model_urls)}")
        return version

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        if time.monotonic() - controller.last_loop > STUCK_AFTER_S:
            raise HTTPException(503, "control loop is stuck")
        return {"status": "alive"}

    @app.get("/readyz")
    async def readyz() -> dict[str, str]:
        if not app.state.is_ready:
            raise HTTPException(503, "database not prepared")
        return {"status": "ready"}

    @app.post("/v1/rollouts", status_code=201, dependencies=needs_key)
    async def start(request: StartRollout) -> dict[str, Any]:
        try:
            return _describe(await store.start_rollout(known(request.canary), request.policy))
        except RolloutConflict as error:
            raise HTTPException(409, str(error)) from error

    @app.get("/v1/rollouts/{rollout_id}", dependencies=needs_key)
    async def show(rollout_id: str) -> dict[str, Any]:
        try:
            rollout = await store.get(rollout_id)
        except KeyError as error:
            raise HTTPException(404, "no such rollout") from error
        return _describe(rollout) | {"events": await store.events(rollout_id)}

    @app.get("/v1/status", dependencies=needs_key)
    async def status() -> dict[str, Any]:
        routing = await store.routing()
        rollout_id = routing.rollout.id if routing.rollout else None
        return {
            "stable": routing.stable,
            "canary": routing.canary,
            "weight": routing.weight,
            "rollout_id": rollout_id,
        }

    @app.put("/v1/stable", dependencies=needs_key)
    async def set_stable(request: SetStable) -> dict[str, Any]:
        await store.force_stable(known(request.version))
        return await status()

    return app


def from_env() -> FastAPI:
    setup_logging()
    settings = ControllerSettings()
    return create_app(Controller(settings, Store(settings.database_url)))
