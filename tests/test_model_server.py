from pathlib import Path

import pytest
from conftest import FEATURES
from fastapi.testclient import TestClient

from canary.artifacts import ArtifactError, load_model
from canary.model_server import create_app
from canary.settings import ModelSettings


@pytest.fixture
def client(model_dir: Path) -> TestClient:
    return TestClient(create_app(ModelSettings(model_version="v1", model_dir=model_dir, metrics_port=0)))


def test_prediction_names_its_version_and_applies_the_cutoff(client: TestClient) -> None:
    with client:
        body = client.post("/predict", json=FEATURES).json()
    assert body["model_version"] == "v1"
    assert body["decision"] == int(body["probability"] > 0.2) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"credit_limit": -1},
        {"pay_status": [0]},
        {"pay_status": [99] * 6},
        {"bill_amounts": ["x"] * 6},
        {"payment_amounts": [-5] * 6},
        {"surprise": 1},
    ],
)
def test_invalid_features_are_rejected(client: TestClient, change: dict[str, object]) -> None:
    with client:
        assert client.post("/predict", json=FEATURES | change).status_code == 422


def test_ready_only_after_the_model_is_loaded(client: TestClient) -> None:
    assert client.get("/readyz").status_code == 503
    with client:
        assert client.get("/readyz").status_code == 200
        assert client.get("/healthz").status_code == 200


def test_tampered_model_file_is_never_unpickled(model_dir: Path) -> None:
    with (model_dir / "v1.joblib").open("ab") as file:
        file.write(b"x")
    with pytest.raises(ArtifactError, match="checksum"):
        load_model(model_dir, "v1")


def test_unknown_version_is_a_clear_error(model_dir: Path) -> None:
    with pytest.raises(ArtifactError, match="v9"):
        load_model(model_dir, "v9")


def test_oversized_body_is_refused(client: TestClient) -> None:
    with client:
        assert client.post("/predict", content=b"x" * 70_000).status_code == 413
        chunks = (b"x" * 10_000 for _ in range(8))  # no content-length header
        assert client.post("/predict", content=chunks).status_code == 413
