"""Fail if freshly computed reports differ from the committed ones. Run train.py and simulate.py first."""

import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).parents[1]
REPORTS = {
    "reports/offline.json": "out/train/reports/offline.json",
    "reports/simulation.json": "out/simulation.json",
}
SHARE_TOLERANCE = 0.005  # for shares and costs; math libraries differ slightly between systems
COUNT_TOLERANCE = 0.05  # relative, for label counts


def differences(committed: Any, fresh: Any, path: str = "") -> list[str]:
    if isinstance(committed, dict) and isinstance(fresh, dict):
        found = []
        for key in sorted(committed.keys() | fresh.keys()):
            found += differences(committed.get(key), fresh.get(key), f"{path}.{key}".lstrip("."))
        return found
    is_number = all(isinstance(value, int | float) for value in (committed, fresh))
    if is_number:
        is_same = abs(committed - fresh) <= max(SHARE_TOLERANCE, COUNT_TOLERANCE * abs(committed) // 1)
    else:
        is_same = committed == fresh
    return [] if is_same else [f"{path}: committed {committed!r}, now {fresh!r}"]


def main() -> None:
    found = []
    for committed, fresh in REPORTS.items():
        pair = (json.loads((ROOT / name).read_text()) for name in (committed, fresh))
        found += [f"{committed} {line}" for line in differences(*pair)]
    print("\n".join(found) or "reports match")
    if found:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
