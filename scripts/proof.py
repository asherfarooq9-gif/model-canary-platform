"""The headline proof: real traffic, three releases, and a list of claims that must hold.

    uv run python scripts/proof.py --stack local             # processes on this machine, no Docker
    uv run python scripts/proof.py --stack kind              # an installed Helm release (as in CI)
    uv run python scripts/proof.py --stack local --control   # protections off: the claims MUST fail

Results go to out/ unless --out is given. Running it again needs no reset.
"""

import argparse
import asyncio
import json
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx2
import numpy as np
from stacks import ROOT, KindStack, LocalStack, Stack

from canary.features import Features

POLICY = {"stages": [0, 10, 50], "min_stage_samples": 100, "min_stage_labels": 100}
# Without the shadow stage, which would often stop a bad model before it answers a single user.
NO_SHADOW = {"stages": [10, 50]}
CRASH_POLICY = {"stages": [50], "min_stage_samples": 100_000}  # never promoted, so it can only crash
ACCEPT_ANYTHING = {"margin": 0.4}  # the control: a quality gate that no longer protects
CONTROL_BREAKS = {"bad_model_rolled_back", "canary_crash_hidden_from_users"}
REQUESTS_PER_SECOND = 40  # well below what the small test cluster can carry
USERS = 3000
LABEL_DELAY_S = 1.0
SETTLE_S = 3.0  # gateways poll the routing every second
SCENARIO_TIMEOUT_S = 240.0


@dataclass
class Traffic:
    statuses: Counter[int | str] = field(default_factory=Counter)
    served_by: Counter[str] = field(default_factory=Counter)
    versions: Counter[str] = field(default_factory=Counter)
    seconds: list[float] = field(default_factory=list)
    labels_lost: int = 0

    @property
    def failed(self) -> int:
        return sum(count for status, count in self.statuses.items() if status != 200)


class Proof:
    def __init__(self, stack: Stack, seed: int, control: bool) -> None:
        self.stack, self.control = stack, control
        self.rng = np.random.default_rng(seed)
        self.rows = np.loadtxt(ROOT / "data/holdout.csv.gz", delimiter=",")
        self.traffic = Traffic()
        self.users = httpx2.AsyncClient(
            base_url=stack.gateway, headers={"x-api-key": stack.user_key}, timeout=10
        )
        self.outcomes = httpx2.AsyncClient(
            base_url=stack.gateway, headers={"x-api-key": stack.feedback_key}, timeout=10
        )
        self.admin = httpx2.AsyncClient(
            base_url=stack.controller, headers={"x-api-key": stack.admin_key}, timeout=10
        )

    async def one_request(self, feedback: asyncio.TaskGroup) -> None:
        row = self.rows[self.rng.integers(len(self.rows))].tolist()
        body = {
            "user_id": f"user-{self.rng.integers(USERS)}",
            "features": Features.from_row(row[:-1]).model_dump(),
        }
        seen, started = self.traffic, time.perf_counter()
        try:
            reply = await self.users.post("/v1/predict", json=body)
        except httpx2.HTTPError as error:
            seen.statuses[type(error).__name__] += 1
            return
        seen.seconds.append(time.perf_counter() - started)
        seen.statuses[reply.status_code] += 1
        if reply.status_code == 200:
            answer = reply.json()
            seen.served_by[answer["served_by"]] += 1
            seen.versions[answer["model_version"]] += 1
            feedback.create_task(self.label_later(answer["prediction_id"], int(row[-1])))

    async def label_later(self, prediction_id: str, label: int) -> None:
        """The true outcome becomes known later than the prediction, as in real life (only much sooner)."""
        seen = self.traffic
        await asyncio.sleep(LABEL_DELAY_S)
        for _ in range(3):
            try:
                body = {"prediction_id": prediction_id, "label": label}
                if (await self.outcomes.post("/v1/feedback", json=body)).status_code == 200:
                    return
            except httpx2.HTTPError:
                await asyncio.sleep(0.5)
        seen.labels_lost += 1

    async def release(self, version: str, policy: dict[str, Any], crash_after: int = 0) -> dict[str, Any]:
        """Start from v1, release `version` under constant traffic, and watch until it ends."""
        self.traffic = Traffic()
        (await self.admin.put("/v1/stable", json={"version": "v1"})).raise_for_status()
        await asyncio.sleep(SETTLE_S)
        started = await self.admin.post("/v1/rollouts", json={"canary": version, "policy": policy})
        started.raise_for_status()
        path, begin = f"/v1/rollouts/{started.json()['id']}", time.monotonic()
        stop = asyncio.Event()

        async def arrivals(group: asyncio.TaskGroup) -> None:
            """Users arrive at a steady rate and do not wait for each other's answers."""
            due = time.monotonic()
            while not stop.is_set():
                group.create_task(self.one_request(group))
                due += 1 / REQUESTS_PER_SECOND
                await asyncio.sleep(max(0.0, due - time.monotonic()))

        async with asyncio.TaskGroup() as group:
            group.create_task(arrivals(group))
            try:
                rollout = await self.watch(path, crash_after)
                took = time.monotonic() - begin
                during = self.traffic
                await asyncio.sleep(SETTLE_S)
                self.traffic = after = Traffic()
                await asyncio.sleep(SETTLE_S)
            finally:
                stop.set()
        return await self.summary(rollout, took, during, after)

    async def watch(self, path: str, crash_after: int) -> dict[str, Any]:
        deadline = time.monotonic() + SCENARIO_TIMEOUT_S
        crashed = False
        while time.monotonic() < deadline:
            if crash_after and not crashed and self.traffic.served_by["canary"] >= crash_after:
                crashed = True
                await asyncio.to_thread(self.stack.kill_model)
            reply = await self.admin.get(path)
            reply.raise_for_status()
            rollout: dict[str, Any] = reply.json()
            if rollout["status"] != "running":
                return rollout
            await asyncio.sleep(0.5)
        return rollout

    async def summary(
        self, rollout: dict[str, Any], took: float, during: Traffic, after: Traffic
    ) -> dict[str, Any]:
        answers = sum(during.statuses.values())
        steps = [
            {key: event[key] for key in ("action", "reason", "pairs", "mean_gain", "stage") if key in event}
            for event in rollout["events"]
        ]
        p50, p95, p99 = np.percentile(np.array(during.seconds) * 1000, [50, 95, 99]).round(1).tolist()
        return {
            "canary": rollout["canary_version"],
            "status": rollout["status"],
            "reason": rollout["reason"],
            "seconds_to_decision": round(took, 1),
            "stable_afterwards": (await self.admin.get("/v1/status")).json()["stable"],
            "user_requests": answers + sum(after.statuses.values()),
            "failed_user_requests": during.failed + after.failed,
            "statuses": {str(key): value for key, value in (during.statuses + after.statuses).items()},
            "served_by_until_settled": dict(during.served_by),
            "versions_after_settling": dict(after.versions),
            "labels_lost": during.labels_lost + after.labels_lost,
            "latency_ms": {"p50": p50, "p95": p95, "p99": p99},
            "requests_per_second": round(during.statuses[200] / (took + SETTLE_S), 1),
            "steps": steps,
        }

    async def run(self) -> dict[str, Any]:
        scenarios = {}
        if not self.control:
            scenarios["good_model"] = await self.release("v2", POLICY)
        bad_policy = POLICY | NO_SHADOW | (ACCEPT_ANYTHING if self.control else {})
        scenarios["bad_model"] = await self.release("v3", bad_policy)
        try:
            scenarios["canary_crash"] = await self.release("v2", CRASH_POLICY, crash_after=100)
        finally:
            await asyncio.to_thread(self.stack.restore_model)
        (await self.admin.put("/v1/stable", json={"version": "v1"})).raise_for_status()
        return scenarios


def judge(scenarios: dict[str, Any]) -> dict[str, bool]:
    bad, crash = scenarios["bad_model"], scenarios["canary_crash"]
    claims = {
        "bad_model_rolled_back": (bad["status"], bad["reason"]) == ("rolled_back", "quality_worse")
        and bad["versions_after_settling"].keys() == {"v1"},
        "bad_model_had_really_served_users": bad["served_by_until_settled"].get("canary", 0) > 0,
        "bad_model_release_failed_no_request": bad["failed_user_requests"] == 0,
        "crashed_canary_rolled_back": (crash["status"], crash["reason"]) == ("rolled_back", "errors")
        and crash["versions_after_settling"].keys() == {"v1"},
        "canary_crash_hidden_from_users": crash["failed_user_requests"] == 0
        and crash["served_by_until_settled"].get("fallback", 0) > 0,
    }
    if good := scenarios.get("good_model"):
        claims["good_model_promoted"] = (good["status"], good["stable_afterwards"]) == ("promoted", "v2")
        claims["good_model_serves_everyone_afterwards"] = good["versions_after_settling"].keys() == {"v2"}
        claims["good_model_release_failed_no_request"] = good["failed_user_requests"] == 0
    return claims


async def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--stack", choices=["local", "kind"], default="local")
    parser.add_argument("--control", action="store_true", help="expect the claims to fail")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--seed", type=int, default=time.time_ns() % 2**32)
    args = parser.parse_args()
    name = f"proof-{args.stack}{'-control' if args.control else ''}.json"
    out = args.out or ROOT / "out" / name

    stack: Stack = LocalStack(fallback=not args.control) if args.stack == "local" else KindStack()
    try:
        scenarios = await Proof(stack, args.seed, args.control).run()
    finally:
        stack.close()
    claims = judge(scenarios)
    failed = {claim for claim, holds in claims.items() if not holds}
    is_expected = failed == (CONTROL_BREAKS if args.control else set())
    result = {
        "stack": args.stack,
        "control": args.control,
        "seed": args.seed,
        "as_expected": is_expected,
        "claims": claims,
        "scenarios": scenarios,
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))
    if not is_expected:
        raise SystemExit(f"unexpected result, failed claims: {sorted(failed)}")


if __name__ == "__main__":
    asyncio.run(main())
