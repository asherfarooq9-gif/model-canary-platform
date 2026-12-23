"""Where the proof runs: plain processes on this machine, or an installed Helm release on kind."""

import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path
from typing import Protocol

import httpx2

ROOT = Path(__file__).parents[1]
NAMESPACE = "canary"
CRASHED = "v2"


class Stack(Protocol):
    gateway: str
    controller: str
    user_key: str
    feedback_key: str
    admin_key: str

    def kill_model(self) -> None: ...
    def restore_model(self) -> None: ...
    def close(self) -> None: ...


def wait_ready(url: str, timeout_s: float = 60) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            if httpx2.get(f"{url}/readyz", timeout=2).status_code == 200:
                return
        except httpx2.HTTPError:
            pass
        time.sleep(0.3)
    raise SystemExit(f"{url} did not become ready")


class LocalStack:
    """Five processes and a SQLite file. The file survives between runs, like a real database would."""

    def __init__(self, fallback: bool) -> None:
        ports = {"v1": 18101, "v2": 18102, "v3": 18103}
        self.gateway, self.controller = "http://127.0.0.1:18100", "http://127.0.0.1:18109"
        self.user_key, self.feedback_key, self.admin_key = (secrets.token_hex(16) for _ in range(3))
        self._ports = ports
        self._processes: dict[str, subprocess.Popen[bytes]] = {}
        folder = ROOT / "out/local"
        folder.mkdir(parents=True, exist_ok=True)
        self._log = (folder / "stack.log").open("ab")
        shared = {
            "DATABASE_URL": f"sqlite+aiosqlite:///{(folder / 'state.db').as_posix()}",
            "MODEL_URLS": json.dumps({name: f"http://127.0.0.1:{port}" for name, port in ports.items()}),
        }
        owner = {"OWNER_DATABASE_URL": shared["DATABASE_URL"], "INITIAL_STABLE": "v1"}
        subprocess.run(
            [sys.executable, "-m", "canary.migrate"],
            env=os.environ | owner,
            cwd=ROOT,
            check=True,
            stderr=self._log,
        )
        try:
            for name in ports:
                self._start_model(name)
            self._start("controller", 18109, shared | {"ADMIN_API_KEY": self.admin_key})
            wait_ready(self.controller)
            gateway_env = {
                "USER_API_KEY": self.user_key,
                "FEEDBACK_API_KEY": self.feedback_key,
                "CANARY_FALLBACK_ENABLED": str(fallback),
            }
            self._start("gateway", 18100, shared | gateway_env)
            for port in (*ports.values(), 18100):
                wait_ready(f"http://127.0.0.1:{port}")
        except BaseException:
            self.close()
            raise

    def _start(self, app: str, port: int, env: dict[str, str], name: str = "") -> None:
        command = [sys.executable, "-m", "uvicorn", "--factory", f"canary.{app}:from_env"]
        self._processes[name or app] = subprocess.Popen(
            [*command, "--port", str(port), "--no-access-log"],
            env=os.environ | {"METRICS_PORT": "0", "OMP_NUM_THREADS": "1"} | env,
            cwd=ROOT,
            stdout=self._log,
            stderr=self._log,
        )

    def _start_model(self, name: str) -> None:
        self._start("model_server", self._ports[name], {"MODEL_VERSION": name}, name)

    def kill_model(self) -> None:
        self._processes[CRASHED].kill()
        self._processes[CRASHED].wait()

    def restore_model(self) -> None:
        self._start_model(CRASHED)
        wait_ready(f"http://127.0.0.1:{self._ports[CRASHED]}")

    def close(self) -> None:
        for process in self._processes.values():
            process.kill()
            process.wait()
        self._log.close()


class KindStack:
    """Uses the release that is already installed. The gateway is reached through a NodePort."""

    def __init__(self) -> None:
        self.gateway, self.controller = "http://127.0.0.1:30080", "http://127.0.0.1:18109"
        self.user_key, self.feedback_key, self.admin_key = (
            os.environ[f"{name}_API_KEY"] for name in ("USER", "FEEDBACK", "ADMIN")
        )
        self._forward = subprocess.Popen(
            ["kubectl", "-n", NAMESPACE, "port-forward", "service/canary-controller", "18109:80"],
            stdout=subprocess.DEVNULL,
        )
        for url in (self.controller, self.gateway):
            wait_ready(url)

    def _kubectl(self, *args: str) -> None:
        subprocess.run(["kubectl", "-n", NAMESPACE, *args], check=True, timeout=120, stdout=sys.stderr)

    def kill_model(self) -> None:
        self._kubectl("scale", f"deployment/canary-model-{CRASHED}", "--replicas=0")
        crash = ["--grace-period=0", "--force", "--ignore-not-found"]
        self._kubectl("delete", "pod", "-l", f"canary/model={CRASHED}", *crash)

    def restore_model(self) -> None:
        self._kubectl("scale", f"deployment/canary-model-{CRASHED}", "--replicas=1")
        self._kubectl("rollout", "status", f"deployment/canary-model-{CRASHED}", "--timeout=100s")

    def close(self) -> None:
        self._forward.terminate()
        self._forward.wait()
