"""Tests for the tunnel gateway: the local half of the cloud-to-operator seam.

    $env:PYTHONPATH="sidecar/src"; $env:STARLIGHT_VOICE_ROOT="<tmp>"
    python sidecar/tests/test_tunnel.py

Runs a real gateway on a loopback port and talks to it with real HTTP. The
receipt root is a temp directory, so the operator's ledger is never touched.
Every refusal is asserted with the status code it must carry.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from starlight_voice.session import ReceiptWriter, TurnEngine
from starlight_voice.tunnel import RateLimiter, TunnelGateway

TOKEN = "test-token-do-not-use-in-prod"


class GatewayProcess:
    """A gateway on an ephemeral loopback port, on a background thread."""

    def __init__(self, root: Path, **overrides) -> None:
        engine = TurnEngine(receipts=ReceiptWriter(root))
        self.gateway = TunnelGateway(token=TOKEN, engine=engine, port=0, **overrides)
        self.thread = threading.Thread(target=self.gateway.serve_forever, daemon=True)

    def __enter__(self) -> "GatewayProcess":
        self.thread.start()
        deadline = time.time() + 10
        while time.time() < deadline and self.gateway.server is None:
            time.sleep(0.02)
        assert self.gateway.server is not None, "gateway did not bind"
        address = self.gateway.server.server_address
        self.url = f"http://{address[0]}:{address[1]}"
        return self

    def __exit__(self, *args: object) -> None:
        self.gateway.stop()
        self.thread.join(timeout=10)

    def post(self, path: str, payload: dict, token: str = TOKEN) -> tuple[int, dict]:
        body = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            self.url + path,
            data=body,
            method="POST",
            headers={"Authorization": f"Bearer {token}", "content-type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read().decode("utf-8"))

    def get(self, path: str, token: str = TOKEN) -> tuple[int, dict]:
        request = urllib.request.Request(self.url + path, headers={"Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read().decode("utf-8"))


def test_turn_round_trip_writes_a_receipt(root: Path) -> None:
    with GatewayProcess(root) as gateway:
        status, payload = gateway.post("/turn", {"text": "hello"})

    assert status == 200, payload
    assert payload["outcome"] == "completed", payload
    assert payload["providers"] == {"stt": "null-stt", "tts": "null-tts"}, payload
    assert "total_ms" in payload["stages_ms"], payload

    ledger = list(root.glob("sessions-*.jsonl"))
    assert ledger, "a tunneled turn must land in the operator ledger"
    receipt = json.loads(ledger[0].read_text(encoding="utf-8").splitlines()[-1])
    assert receipt["outcome"] == "completed"
    assert receipt["transcript"] == "hello"


def test_the_gate_applies_to_the_cloud_too(root: Path) -> None:
    with GatewayProcess(root) as gateway:
        status, payload = gateway.post("/turn", {"text": "open the browser and search the docs"})

    assert status == 200, payload
    assert payload["outcome"] == "blocked", "a cloud request is not exempt from the approval gate"
    assert "confirmation" in payload["reply"].lower()


def test_wrong_token_is_401_and_no_token_configured_is_total_refusal(root: Path) -> None:
    with GatewayProcess(root) as gateway:
        status, _ = gateway.post("/turn", {"text": "hello"}, token="wrong")
        assert status == 401, "a bad token must be refused"

        status, _ = gateway.get("/status", token="wrong")
        assert status == 401

    unconfigured = TunnelGateway(token="", engine=TurnEngine(receipts=ReceiptWriter(root)))
    try:
        unconfigured.handle_turn(b'{"text":"hello"}', "Bearer anything")
        raise AssertionError("an unconfigured tunnel must refuse everything")
    except Exception as failure:
        assert getattr(failure, "status", None) == 503, failure


def test_unknown_paths_and_bad_bodies_fail_closed(root: Path) -> None:
    with GatewayProcess(root) as gateway:
        status, _ = gateway.post("/shell", {"text": "hello"})
        assert status == 404

        status, _ = gateway.get("/status")
        assert status == 200  # correct token on a real path works

        status, payload = gateway.post("/turn", {})
        assert status == 400, "a turn without text is a bad request, not a no_output"

        status, _ = gateway.get("/etc/passwd")
        assert status == 404

        status, _ = gateway.get("/healthz", token="wrong")
        assert status == 200, "healthz is liveness, not data; it answers without a token"


def test_rate_limit_is_a_budget_not_a_lock(root: Path) -> None:
    with GatewayProcess(root, per_minute=3) as gateway:
        statuses = [gateway.post("/turn", {"text": "hello"})[0] for _ in range(4)]

    assert statuses[:3] == [200, 200, 200], statuses
    assert statuses[3] == 429, "the fourth turn inside the window must be refused"


def test_rate_limiter_window_slides(tmp_dir: Path) -> None:
    limiter = RateLimiter(2)
    assert limiter.allow(now=0.0)
    assert limiter.allow(now=0.1)
    assert not limiter.allow(now=0.2), "third hit inside the window is refused"
    assert limiter.allow(now=61.0), "the window slides and old hits expire"


if __name__ == "__main__":
    import tempfile

    failures = 0
    for name, function in sorted(globals().items()):
        if not name.startswith("test_") or not callable(function):
            continue
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            try:
                function(tmp)
                print(f"PASS {name}")
            except AssertionError as error:
                failures += 1
                print(f"FAIL {name}: {error}")
    raise SystemExit(1 if failures else 0)
