"""A deterministic agent that uses tools.

This is P2's first half: a real tool call behind the event stream, with no model
and no key. It answers a narrow class of questions from real files and says so
plainly when a question is outside that class.

The point is not to be clever. It is to make the pipeline honest end to end:
a question arrives, a named tool runs, its real output is carried in
TOOL_CALL_RESULT, and the text is generated from that same output rather than
from a guess. A model can replace `respond()` later without touching the
transport, the events, or the tools.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from .tools import Registry, builtin_registry

STATUS_WORDS = ("status", "estate", "health", "queue", "heartbeat", "pending", "lag")


def _id() -> str:
    return f"tc_{uuid.uuid4().hex[:12]}"


class DeterministicAgent:
    """Picks a tool by intent and composes the reply from the tool's own output."""

    mode = "deterministic-tools"

    def __init__(self, registry: Registry | None = None):
        self.registry = registry or builtin_registry()

    def _pick(self, message: str) -> str | None:
        lowered = message.lower()
        if any(word in lowered for word in STATUS_WORDS):
            return "estate_status"
        return None

    def respond(self, message: str) -> dict[str, Any]:
        tool_calls: list[dict[str, Any]] = []
        name = self._pick(message or "")

        if name is None:
            return {
                "reply": (
                    "I can report estate status - pending envelopes, heartbeat ages and the "
                    "allocation version. Anything beyond that is not wired yet, so I have not "
                    "guessed at an answer."
                ),
                "toolCalls": tool_calls,
                "mode": self.mode,
                "grounding": {"tools": self.registry.names()},
            }

        result = self.registry.call(name, {})
        tool_calls.append(
            {
                "id": _id(),
                "name": name,
                "arguments": {},
                "result": json.dumps(result, sort_keys=True),
            }
        )

        pending = result.get("pendingEnvelopes", 0)
        beats = result.get("heartbeatAgeHours") or {}
        freshest = min((v for v in beats.values() if v is not None), default=None)
        oldest = max((v for v in beats.values() if v is not None), default=None)

        if fresh := freshest:
            beat_line = f"Stalest heartbeat {oldest} h, freshest {fresh} h." if oldest != fresh else f"Heartbeats {fresh} h old."
        else:
            beat_line = "No heartbeat files found."

        return {
            "reply": (
                f"{pending} pending envelope(s). {beat_line} "
                f"Allocation {result.get('allocationSchema')} updated {result.get('allocationUpdated')}. "
                "Read from disk by the estate_status tool, not summarised by a model."
            ),
            "toolCalls": tool_calls,
            "mode": self.mode,
            "grounding": {"tool": name, "observedAt": result.get("allocationUpdated")},
        }
