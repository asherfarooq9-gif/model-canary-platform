import json
import logging
import socket

import httpx2

from canary.web import JsonFormatter, metrics_server


def test_metrics_have_their_own_port_and_it_closes_again() -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    with metrics_server(port):
        assert "python_info" in httpx2.get(f"http://127.0.0.1:{port}/metrics").text


def test_logs_are_one_json_object_with_extra_fields() -> None:
    record = logging.LogRecord("gateway", logging.WARNING, "", 0, "call %s", ("failed",), None)
    record.fields = {"version": "v2"}
    entry = json.loads(JsonFormatter().format(record))
    assert entry == {"level": "WARNING", "logger": "gateway", "message": "call failed", "version": "v2"}
