"""The public API. Picks a model per user, protects the user from canary failures, records evidence.

Start with: uvicorn --factory canary.gateway:from_env
"""

import asyncio
import collections
import logging
import time
import uuid
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Literal

import httpx2
from fastapi import Depends, FastAPI, HTTPException
from prometheus_client import Counter, Gauge, Histogram
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from canary.features import Features
from canary.loops import repeat
from canary.model_server import ModelReply
from canary.routing import is_canary_user
from canary.settings import GatewaySettings
from canary.store import DATABASE_ERRORS, Comparison, Rollout, Routing, Store
from canary.web import BodyLimit, handle_database_errors, metrics_server, require_key, setup_logging

log = logging.getLogger("gateway")

ANSWERS = Counter("gateway_answers_total", "Answers sent to users", ["served_by"])
SECONDS = Histogram("gateway_request_seconds", "Time until the user has an answer")
MODEL_CALLS = Counter("gateway_model_calls_total", "Calls to model servers", ["version", "result"])
DROPPED = Counter("gateway_evidence_dropped_total", "Comparisons lost", ["reason"])
WEIGHT = Gauge("gateway_canary_weight_percent", "Share of users this gateway sends to the canary")

FLUSH_S = 0.25
BATCH = 500
DRAIN_ATTEMPTS = 5

ServedBy = Literal["stable", "canary", "fallback"]


class Answer(BaseModel):
    prediction_id: str
    model_version: str
    served_by: ServedBy
    decision: int
    probability: float


class PredictRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: str = Field(min_length=1, max_length=128)
    features: Features


class Feedback(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prediction_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    label: int = Field(ge=0, le=1)


@dataclass(frozen=True)
class Call:
    reply: ModelReply | None  # None = the model failed to give a usable answer
    ms: float


class Gateway:
    def __init__(self, settings: GatewaySettings, store: Store, client: httpx2.AsyncClient) -> None:
        self.settings = settings
        self.store = store
        self._client = client
        self._routing: Routing | None = None
        self._last_beat = 0.0
        self._background: set[asyncio.Task[None]] = set()
        self._queue: asyncio.Queue[Comparison] = asyncio.Queue(settings.max_queue)
        self._unsaved: list[Comparison] = []
        self._lost: collections.Counter[str] = (
            collections.Counter()
        )  # rollout -> dropped comparisons, not saved yet

    @property
    def is_ready(self) -> bool:
        return self._routing is not None

    async def refresh(self) -> None:
        routing = await self.store.routing()
        if self._routing is None or routing.heartbeat != self._routing.heartbeat:
            self._last_beat = time.monotonic()
        self._routing = routing
        rollout = self._live_rollout()
        WEIGHT.set(rollout.weight if rollout else 0)

    def _live_rollout(self) -> Rollout | None:
        """Dead-man switch: without controller or database nobody can stop a bad canary, so drop it."""
        is_watched = time.monotonic() - self._last_beat <= self.settings.stale_after_s
        return self._routing.rollout if self._routing and is_watched else None

    async def predict(self, user_id: str, features: dict[str, Any]) -> Answer | None:
        """Return an answer, or None when no model could give one."""
        assert self._routing  # noqa: S101 - the readiness probe holds traffic back until this is set
        prediction_id = uuid.uuid4().hex
        stable, rollout = self._routing.stable, self._live_rollout()
        with SECONDS.time():
            if rollout is None:
                reply, served_by = await self._ask_stable(stable, features), "stable"
            else:
                reply, served_by = await self._ask_both(prediction_id, user_id, stable, rollout, features)
        ANSWERS.labels(served_by if reply else "nobody").inc()
        if reply is None:
            return None
        return Answer(prediction_id=prediction_id, served_by=served_by, **reply.model_dump())

    async def _ask_stable(self, version: str, features: dict[str, Any]) -> ModelReply | None:
        first = await self._call(version, features)
        return first.reply or (await self._call(version, features)).reply

    async def _ask_both(
        self, prediction_id: str, user_id: str, stable: str, rollout: Rollout, features: dict[str, Any]
    ) -> tuple[ModelReply | None, ServedBy]:
        """Ask both models at once. The user waits only for the one that serves them."""
        serve_canary = is_canary_user(user_id, rollout.id, rollout.weight)
        if not serve_canary and len(self._background) >= self.settings.max_background:
            self._lose(rollout.id, "busy")
            return await self._ask_stable(stable, features), "stable"
        versions = [stable, rollout.canary_version]
        if int(prediction_id[-1], 16) % 2:  # random order, or the second model always looks a bit slower
            versions.reverse()
        calls = {version: asyncio.create_task(self._call(version, features)) for version in versions}
        stable_call, canary_call = calls[stable], calls[rollout.canary_version]
        self._spawn(self._record(prediction_id, rollout, serve_canary, stable_call, canary_call))
        if serve_canary:
            reply = (await canary_call).reply
            if reply or not self.settings.canary_fallback_enabled:
                return reply, "canary"
            return (await stable_call).reply or (await self._call(stable, features)).reply, "fallback"
        return (await stable_call).reply or (await self._call(stable, features)).reply, "stable"

    async def _call(self, version: str, features: dict[str, Any]) -> Call:
        started = time.perf_counter()
        reply = None
        try:
            url = self.settings.model_urls[version] + "/predict"
            async with asyncio.timeout(self.settings.model_timeout_s):
                response = await self._client.post(url, json=features)
            response.raise_for_status()
            reply = ModelReply.model_validate_json(response.content)
            result = "ok"
        except (httpx2.HTTPError, TimeoutError, ValidationError, KeyError) as error:
            result = type(error).__name__
            log.warning("model call failed", extra={"fields": {"version": version, "error": result}})
        MODEL_CALLS.labels(version, result).inc()
        return Call(reply, (time.perf_counter() - started) * 1000)

    async def _record(
        self,
        prediction_id: str,
        rollout: Rollout,
        served_canary: bool,
        stable_call: asyncio.Task[Call],
        canary_call: asyncio.Task[Call],
    ) -> None:
        stable, canary = await stable_call, await canary_call
        comparison = Comparison(
            prediction_id=prediction_id,
            rollout_id=rollout.id,
            stage=rollout.stage,
            served_canary=served_canary,
            stable_decision=stable.reply.decision if stable.reply else None,
            canary_decision=canary.reply.decision if canary.reply else None,
            stable_slow=stable.ms > rollout.policy.slow_ms,
            canary_slow=canary.ms > rollout.policy.slow_ms,
        )
        try:
            self._queue.put_nowait(comparison)
        except asyncio.QueueFull:
            self._lose(rollout.id, "queue_full")

    def _lose(self, rollout_id: str, reason: str) -> None:
        """The controller must know how much it cannot see, so losses are saved like other evidence."""
        DROPPED.labels(reason).inc()
        self._lost[rollout_id] += 1

    def _spawn(self, work: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(work)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def flush(self) -> None:
        """Save one batch. After a failure the batch stays in memory; saving it twice is harmless."""
        while len(self._unsaved) < BATCH and not self._queue.empty():
            self._unsaved.append(self._queue.get_nowait())
        if self._unsaved:
            await self.store.add_comparisons(self._unsaved)
            self._unsaved = []
        if self._lost:
            lost, self._lost = self._lost, collections.Counter()
            try:
                await self.store.add_losses(lost)
            except DATABASE_ERRORS:
                self._lost += lost
                raise

    async def close(self) -> None:
        await self._client.aclose()
        await self.store.close()

    async def drain(self) -> None:
        """Before shutdown: let open comparisons finish and save what is left, with bounded retries."""
        if self._background:
            await asyncio.wait(self._background, timeout=self.settings.model_timeout_s * 2)
        failures = 0
        while self._unsaved or self._lost or not self._queue.empty():
            try:
                await self.flush()
            except DATABASE_ERRORS:
                failures += 1
                if failures == DRAIN_ATTEMPTS:
                    lost = len(self._unsaved) + self._queue.qsize()
                    DROPPED.labels("shutdown").inc(lost)
                    log.exception("evidence lost at shutdown", extra={"fields": {"rows": lost}})
                    return
                await asyncio.sleep(0.05 * 2**failures)


def create_app(gateway: Gateway) -> FastAPI:
    settings = gateway.settings

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        with metrics_server(settings.metrics_port):
            try:
                await gateway.refresh()
            except DATABASE_ERRORS:
                log.warning("database not reachable yet, staying unready")
            stop = asyncio.Event()
            async with asyncio.TaskGroup() as loops:
                loops.create_task(repeat(gateway.refresh, settings.tick_s, stop))
                loops.create_task(repeat(gateway.flush, FLUSH_S, stop))
                yield
                stop.set()
            await gateway.drain()
            await gateway.close()

    app = FastAPI(title="canary-gateway", lifespan=lifespan)
    app.add_middleware(BodyLimit)
    handle_database_errors(app)
    needs_user_key = [Depends(require_key(settings.user_api_key))]
    needs_feedback_key = [Depends(require_key(settings.feedback_api_key))]

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "alive"}

    @app.get("/readyz")
    async def readyz() -> dict[str, str]:
        if not gateway.is_ready:
            raise HTTPException(503, "routing not loaded yet")
        return {"status": "ready"}

    @app.post("/v1/predict", dependencies=needs_user_key)
    async def predict(request: PredictRequest) -> Answer:
        if not gateway.is_ready:
            raise HTTPException(503, "routing not loaded yet", {"Retry-After": "1"})
        answer = await gateway.predict(request.user_id, request.features.model_dump())
        if answer is None:
            raise HTTPException(503, "no model could answer", {"Retry-After": "1"})
        return answer

    @app.post("/v1/feedback", dependencies=needs_feedback_key)
    async def feedback(body: Feedback) -> dict[str, bool]:
        return {"recorded": await gateway.store.add_label(body.prediction_id, body.label)}

    return app


def from_env() -> FastAPI:
    setup_logging()
    settings = GatewaySettings()
    client = httpx2.AsyncClient(limits=httpx2.Limits(max_connections=400, max_keepalive_connections=100))
    return create_app(Gateway(settings, Store(settings.database_url), client))
