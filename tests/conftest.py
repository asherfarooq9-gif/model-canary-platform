import json
from collections.abc import AsyncIterator
from pathlib import Path

import joblib
import numpy as np
import pytest
from sklearn.linear_model import LogisticRegression

from canary.artifacts import sha256
from canary.features import ROW_WIDTH
from canary.store import Store

FEATURES = {
    "credit_limit": 20000,
    "pay_status": [2, 2, -1, -1, -2, -2],
    "bill_amounts": [3913, 3102, 689, 0, 0, 0],
    "payment_amounts": [0, 689, 0, 0, 0, 0],
}
USER_KEY = "test-user-key-0123456789"
FEEDBACK_KEY = "test-feedback-key-0123456789"
ADMIN_KEY = "test-admin-key-0123456789"


@pytest.fixture
def model_dir(tmp_path: Path) -> Path:
    """A tiny real model: high credit limit means default."""
    rows = np.zeros((40, ROW_WIDTH))
    rows[20:, 0] = 10.0
    model = LogisticRegression().fit(rows, np.repeat([0, 1], 20))
    joblib.dump(model, tmp_path / "v1.joblib")
    entry = {"file": "v1.joblib", "sha256": sha256(tmp_path / "v1.joblib"), "cutoff": 0.2}
    (tmp_path / "manifest.json").write_text(json.dumps({"v1": entry}))
    return tmp_path


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[Store]:
    store = Store(f"sqlite+aiosqlite:///{(tmp_path / 'state.db').as_posix()}")
    await store.create_schema(initial_stable="v1")
    yield store
    await store.close()
