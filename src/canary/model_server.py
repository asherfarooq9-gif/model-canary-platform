"""Serves one model version. Start with: uvicorn --factory canary.model_server:from_env"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from prometheus_client import Counter, Histogram
from pydantic import BaseModel

from canary.artifacts import load_model
from canary.features import Features
from canary.settings import ModelSettings
from canary.web import BodyLimit, metrics_server, setup_logging

DECISIONS = Counter("model_decisions_total", "Predictions made", ["version", "decision"])
SECONDS = Histogram("model_predict_seconds", "Time spent inside the model", ["version"])


class ModelReply(BaseModel):
    model_version: str
    decision: int
    probability: float


def create_app(settings: ModelSettings) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.model = load_model(settings.model_dir, settings.model_version)
        with metrics_server(settings.metrics_port):
            yield

    app = FastAPI(title="model-server", lifespan=lifespan)
    app.add_middleware(BodyLimit)
    app.state.model = None

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "alive"}

    @app.get("/readyz")
    def readyz(request: Request) -> dict[str, str]:
        if request.app.state.model is None:
            raise HTTPException(503, "model not loaded")
        return {"status": "ready", "model_version": settings.model_version}

    @app.post("/predict")
    def predict(features: Features, request: Request) -> ModelReply:
        with SECONDS.labels(settings.model_version).time():
            decision, probability = request.app.state.model.predict(features.to_row())
        DECISIONS.labels(settings.model_version, decision).inc()
        return ModelReply(model_version=settings.model_version, decision=decision, probability=probability)

    return app


def from_env() -> FastAPI:
    setup_logging()
    return create_app(ModelSettings())
