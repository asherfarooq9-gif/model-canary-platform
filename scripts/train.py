"""Train the three model versions and write the replay data. Everything downstream uses these files.

uv run python scripts/train.py            # writes to out/train, never touches committed files
uv run python scripts/train.py --out .    # refresh the committed models, data and report
"""

import argparse
import gzip
import hashlib
import json
from pathlib import Path
from typing import Any

import httpx2
import joblib
import numpy as np
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from canary.artifacts import sha256
from canary.features import Features
from canary.policy import Policy, cost

URL = "https://openml.org/data/v1/download/21854402/default-of-credit-card-clients.arff"
DATA_SHA256 = "6b621ff9f006c875dcda4ea4163db3574773caa89f06bb36b81973af8062a3f7"
CACHE = Path("data/raw/default-of-credit-card-clients.arff")
SEED = 0
FALSE_ALARM_COST = Policy().false_alarm_cost
# A decision theory result: flag a customer when p * 1 > (1 - p) * false_alarm_cost. Not tuned on any data.
CHEAPEST_CUTOFF = FALSE_ALARM_COST / (1 + FALSE_ALARM_COST)
# Columns: id, limit, sex, education, marriage, age, 6 x pay status, 6 x bill, 6 x payment, label.
# Sex, education, marriage and age are left out on purpose: lending decisions should not use them.
FEATURE_COLUMNS = [1, *range(6, 24)]
LABEL_COLUMN = 24


def raw_text() -> str:
    if not CACHE.exists():
        response = httpx2.get(URL, follow_redirects=True, timeout=60)
        response.raise_for_status()
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        CACHE.write_bytes(response.content)
    content = CACHE.read_bytes()
    if hashlib.sha256(content).hexdigest() != DATA_SHA256:
        raise SystemExit(f"{CACHE} is not the expected file, delete it and try again")
    return content.decode()


def load() -> tuple[Any, Any]:
    body = raw_text().split("@DATA")[1]
    table = np.array([line.split(",") for line in body.split() if line], dtype=float)
    for row in table[:, FEATURE_COLUMNS]:
        Features.from_row(row.tolist())  # the training data must satisfy the serving contract
    return table[:, FEATURE_COLUMNS], table[:, LABEL_COLUMN].astype(int)


def report(estimator: Any, cutoff: float, x: Any, y: Any) -> dict[str, float]:
    probability = estimator.predict_proba(x)[:, 1]
    decision = (probability > cutoff).astype(int)
    costs = [cost(label, choice, FALSE_ALARM_COST) for label, choice in zip(y, decision, strict=True)]
    return {
        "cutoff": round(cutoff, 4),
        "cost_per_decision": round(float(np.mean(costs)), 4),
        "accuracy": round(float((decision == y).mean()), 4),
        "roc_auc": round(float(roc_auc_score(y, probability)), 4),
        "share_flagged": round(float(decision.mean()), 4),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path("out/train"))
    out: Path = parser.parse_args().out
    for folder in ("models", "data", "reports"):
        (out / folder).mkdir(parents=True, exist_ok=True)

    x, y = load()
    order = np.random.default_rng(SEED).permutation(len(x))
    train, holdout = order[: len(x) // 2], order[len(x) // 2 :]
    logistic = make_pipeline(StandardScaler(), LogisticRegression(max_iter=500)).fit(x[train], y[train])
    boosted = HistGradientBoostingClassifier(
        max_iter=150, learning_rate=0.05, max_leaf_nodes=15, random_state=SEED
    ).fit(x[train], y[train])
    versions = {
        "v1": (logistic, CHEAPEST_CUTOFF, "logistic regression, cost-based cutoff"),
        "v2": (boosted, CHEAPEST_CUTOFF, "gradient boosting, cost-based cutoff"),
        "v3": (logistic, 0.5, "v1 shipped with the library's default cutoff of 0.5 (the planted mistake)"),
    }
    manifest, metrics = {}, {}
    for name, (estimator, cutoff, note) in versions.items():
        path = out / "models" / f"{name}.joblib"
        joblib.dump(estimator, path, compress=3)
        manifest[name] = {"file": path.name, "sha256": sha256(path), "cutoff": cutoff, "note": note}
        metrics[name] = {"note": note, **report(estimator, cutoff, x[holdout], y[holdout])}
    (out / "models/manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")

    rows = [",".join(f"{value:.0f}" for value in (*x[i], y[i])) for i in holdout]
    with (out / "data/holdout.csv.gz").open("wb") as raw, gzip.GzipFile("", "wb", 9, raw, mtime=0) as file:
        file.write(("\n".join(rows) + "\n").encode())
    summary = {"train_rows": len(train), "holdout_rows": len(holdout), "models": metrics}
    summary["default_rate"] = round(float(y[holdout].mean()), 4)
    (out / "reports/offline.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
