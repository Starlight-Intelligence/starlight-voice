"""Integration test for the MCP surface: a real stdio JSON-RPC client against
the real server process. No SDK client, no mocks.

    $env:PYTHONPATH="sidecar/src"; $env:STARLIGHT_VOICE_ROOT="<tmp>"
    python sidecar/tests/test_mcp_server.py

Spawns `python -m starlight_voice.mcp_server` as a subprocess, performs the MCP
handshake over its actual stdin/stdout, lists tools and calls one. The receipt
root is a temp directory, so the test never touches the operator's ledger.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

PROTOCOL_VERSION = "2024-11-05"
INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": PROTOCOL_VERSION,
        "capabilities": {},
        "clientInfo": {"name": "voice-mcp-probe", "version": "0.0.1"},
    },
}
INITIALIZED = {"jsonrpc": "2.0", "method": "notifications/initialized"}


class McpClient:
    def __init__(self, process: subprocess.Popen) -> None:
        self.process = process
        self._next_id = 2

    def request(self, method: str, params: dict | None = None) -> dict:
        self.process.stdin.write(
            json.dumps({"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params or {}}) + "\n"
        )
        self.process.stdin.flush()
        self._next_id += 1
        return self._read_response()

    def notify(self, method: str) -> None:
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method}) + "\n")
        self.process.stdin.flush()

    def _read_response(self) -> dict:
        while True:
            line = self.process.stdout.readline()
            if not line:
                raise AssertionError("server closed its stdio before answering")
            message = json.loads(line)
            if "id" in message:
                return message


def start_server(root: Path) -> McpClient:
    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")  # sidecar/src
    environment["STARLIGHT_VOICE_ROOT"] = str(root)
    process = subprocess.Popen(
        [sys.executable, "-m", "starlight_voice.mcp_server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=environment,
    )
    return McpClient(process)


def stop(client: McpClient) -> None:
    client.process.stdin.close()
    client.process.wait(timeout=10)


def test_handshake_lists_three_tools(root: Path) -> None:
    client = start_server(root)
    try:
        initialized = client.request("initialize", INIT["params"])
        assert "result" in initialized, initialized
        server_info = initialized["result"].get("serverInfo", {})
        assert server_info.get("name") == "starlight-voice", server_info
        client.notify("notifications/initialized")

        listed = client.request("tools/list", {})
        tools = {tool["name"] for tool in listed["result"]["tools"]}
        assert tools == {"voice_turn", "voice_status", "voice_receipts"}, tools
        for tool in listed["result"]["tools"]:
            assert "inputSchema" in tool, f"{tool['name']} has no input schema"
    finally:
        stop(client)


def test_voice_turn_completes_and_writes_a_receipt(root: Path) -> None:
    client = start_server(root)
    try:
        client.request("initialize", INIT["params"])
        client.notify("notifications/initialized")

        called = client.request("tools/call", {"name": "voice_turn", "arguments": {"text": "hello"}})
        content = called["result"]["content"]
        assert content[0]["type"] == "text", content
        payload = json.loads(content[0]["text"])

        assert payload["outcome"] == "completed", payload
        assert payload["reply"], "a completed turn must reply"
        assert payload["providers"] == {"stt": "null-stt", "tts": "null-tts"}, "providers must be named honestly"
        assert "total_ms" in payload["stages_ms"], payload

        ledger = list(root.glob("sessions-*.jsonl"))
        assert ledger, "the MCP turn must land in the receipt ledger"
        receipt = json.loads(ledger[0].read_text(encoding="utf-8").splitlines()[0])
        assert receipt["outcome"] == "completed"
        assert receipt["transcript"] == "hello"
    finally:
        stop(client)


def test_voice_turn_blocks_browser_actions_without_confirmation(root: Path) -> None:
    client = start_server(root)
    try:
        client.request("initialize", INIT["params"])
        client.notify("notifications/initialized")

        called = client.request(
            "tools/call",
            {"name": "voice_turn", "arguments": {"text": "open the browser and search the docs"}},
        )
        payload = json.loads(called["result"]["content"][0]["text"])
        assert payload["outcome"] == "blocked", payload
        assert "confirmation" in payload["reply"].lower()
    finally:
        stop(client)


def test_unknown_tool_is_an_in_band_error(root: Path) -> None:
    """The MCP spec puts tool-call failures in band: result.isError, not a JSON-RPC error."""
    client = start_server(root)
    try:
        client.request("initialize", INIT["params"])
        client.notify("notifications/initialized")
        failed = client.request("tools/call", {"name": "nope", "arguments": {}})
        assert failed["result"]["isError"] is True, failed
        assert "Unknown tool" in failed["result"]["content"][0]["text"], failed
    finally:
        stop(client)


if __name__ == "__main__":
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
