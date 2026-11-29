"""MCP surface over the turn engine: the operator as a tool for every harness.

The estate's agent-native doctrine says every product ships an MCP server. This
is that server. It exposes the turn engine built in `session.py` behind the
official MCP SDK, so Claude Code, OpenCode, Hermes, Grok or any other MCP
client can run a voice turn and read its receipts.

Tools:
    voice_turn    run one turn (text in, outcome + reply + metrics out)
    voice_status  providers and the last receipt
    voice_receipts  tail the session ledger

Providers: the engine defaults to the null providers until real STT/TTS keys
are wired, and every result says which providers served the turn. A tool that
pretends to be a real voice lane would be a lie an agent could not detect.

Run:  python -m starlight_voice.mcp_server     (stdio transport)
"""

from __future__ import annotations

import json
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from .session import ReceiptWriter, TurnEngine

mcp = FastMCP("starlight-voice")

_engine = TurnEngine()
_receipts = ReceiptWriter.default()


def _receipt_records(limit: int) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    for path in sorted(_receipts.root.glob("sessions-*.jsonl"), reverse=True):
        lines = path.read_text(encoding="utf-8").splitlines()
        for line in reversed(lines):
            if len(records) >= limit:
                return records
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue  # a torn line from a concurrent write is skipped, never fatal
    return records


@mcp.tool()
async def voice_turn(text: str, confirmed: bool = False) -> str:
    """Run one Starlight Voice turn. Returns outcome, spoken reply, route and per-stage metrics.

    Use for: asking the operator anything, or executing a confirmed browser/cli
    action with confirmed=true. The reply is what the operator would speak.
    """
    result = await _engine.run_turn(b"", hint=text, confirmed=confirmed)
    return json.dumps(
        {
            "outcome": result["outcome"],
            "transcript": result["transcript"],
            "reply": result["reply"],
            "route": result["route"],
            "providers": result["metrics"]["providers"],
            "stages_ms": result["metrics"]["stages_ms"],
        },
        ensure_ascii=False,
    )


@mcp.tool()
async def voice_status() -> str:
    """Report the operator's current providers and the most recent turn receipt."""
    last = _receipt_records(1)
    return json.dumps(
        {
            "providers": {"stt": _engine.stt.name, "tts": _engine.tts.name},
            "last_receipt": last[0] if last else None,
        },
        ensure_ascii=False,
    )


@mcp.tool()
async def voice_receipts(limit: int = 5) -> str:
    """Tail the operator's turn ledger: outcome, transcript and timings per turn."""
    return json.dumps(_receipt_records(max(1, min(limit, 50))), ensure_ascii=False)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
