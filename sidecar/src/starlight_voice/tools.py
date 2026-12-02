"""Read-only tools for the voice agent.

A tool is a named function with a fixed signature. There is no shell, no path
argument that reaches an interpreter, and no tool that mutates anything. The
registry is the allow-list: a name not in it cannot be called, and that is
tested.

Every tool returns a dict. The agent serialises it into a TOOL_CALL_RESULT so a
UI can render the real numbers instead of a model's paraphrase of them.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

HOME = Path(os.environ.get("USERPROFILE", str(Path.home())))
ALLOCATION = HOME / ".agent-harness" / "fleet-allocation.json"
BUS = Path(os.environ.get("STARLIGHT_BUS_ROOT", str(HOME / ".starlight" / "swarm-bus")))


def _parse(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    except ValueError:
        return None


def _age_hours(value: Any) -> float | None:
    dt = _parse(value)
    if dt is None:
        return None
    return round((datetime.now(UTC) - dt).total_seconds() / 3600, 1)


def estate_status(args: dict[str, Any] | None = None) -> dict[str, Any]:
    """Pending work, heartbeat ages and the allocation's own version.

    Reads files only. No subprocess, so it is safe to call from a voice turn and
    cheap enough to run on every request.
    """
    pending = 0
    per_machine: dict[str, int] = {}
    inbox = BUS / "inbox"
    if inbox.exists():
        for box in inbox.glob("to-*"):
            count = 0
            for envelope in box.glob("*.json"):
                try:
                    data = json.loads(envelope.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if data.get("status", "pending") == "pending":
                    count += 1
            if count:
                per_machine[box.name[3:]] = count
            pending += count

    heartbeats: dict[str, float | None] = {}
    hb_dir = BUS / "heartbeats"
    if hb_dir.exists():
        for hb in hb_dir.glob("*.json"):
            try:
                data = json.loads(hb.read_text(encoding="utf-8"))
            except Exception:
                continue
            heartbeats[hb.stem] = _age_hours(data.get("ts") or data.get("at"))

    schema = "unknown"
    updated = "unknown"
    if ALLOCATION.exists():
        try:
            alloc = json.loads(ALLOCATION.read_text(encoding="utf-8"))
            schema = alloc.get("schema", "unknown")
            updated = alloc.get("updated", "unknown")
        except Exception:
            pass

    return {
        "pendingEnvelopes": pending,
        "pendingByMachine": per_machine,
        "heartbeatAgeHours": heartbeats,
        "allocationSchema": schema,
        "allocationUpdated": updated,
    }


class Registry:
    """The allow-list. `call` raises on an unknown name rather than guessing."""

    def __init__(self, tools: dict[str, tuple[str, Callable[[dict[str, Any]], dict[str, Any]]]]):
        self._tools = dict(tools)

    def names(self) -> list[str]:
        return sorted(self._tools)

    def describe(self) -> list[dict[str, str]]:
        return [{"name": n, "description": d} for n, (d, _fn) in sorted(self._tools.items())]

    def call(self, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        if name not in self._tools:
            raise KeyError(f"unknown tool: {name}")
        _description, fn = self._tools[name]
        return fn(args or {})


def builtin_registry() -> Registry:
    return Registry(
        {
            "estate_status": (
                "Pending bus envelopes, heartbeat ages and the allocation version. Read-only.",
                estate_status,
            ),
        }
    )
