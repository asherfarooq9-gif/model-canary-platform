"""Loads model files. Joblib files can run code when opened, so the checksum is verified first."""

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import joblib


class ArtifactError(RuntimeError):
    pass


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@dataclass(frozen=True)
class Model:
    version: str
    cutoff: float
    estimator: Any

    def predict(self, row: list[float]) -> tuple[int, float]:
        """Return (decision, probability of default). Decision 1 = treat as a likely default."""
        probability = float(self.estimator.predict_proba([row])[0, 1])
        return int(probability > self.cutoff), probability


def load_model(directory: Path, version: str) -> Model:
    manifest = json.loads((directory / "manifest.json").read_text())
    if version not in manifest:
        raise ArtifactError(f"model {version!r} is not in the manifest (has: {', '.join(manifest)})")
    entry = manifest[version]
    path = directory / entry["file"]
    if sha256(path) != entry["sha256"]:
        raise ArtifactError(f"{path.name}: checksum does not match the manifest")
    return Model(version, float(entry["cutoff"]), joblib.load(path))
