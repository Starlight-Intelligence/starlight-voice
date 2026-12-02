"""The deterministic agent: tool selection, real results, honest refusals.

No model, no key. These tests pin the property that matters: the prose is derived
from the tool's own output, and a question outside the agent's class is refused
rather than guessed at.
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from starlight_voice import agui_events as agui
from starlight_voice.agent import DeterministicAgent
from starlight_voice.tools import Registry, builtin_registry, estate_status

FAKE_RESULT = {
    "pendingEnvelopes": 3,
    "pendingByMachine": {"c940": 2, "yogabook": 1},
    "heartbeatAgeHours": {"c940": 0.5, "yogabook": 2.0},
    "allocationSchema": "starlight.fleet-allocation.v2",
    "allocationUpdated": "2026-12-02",
}


def fake_registry() -> Registry:
    return Registry({"estate_status": ("stub", lambda _args: dict(FAKE_RESULT))})


class AgentTests(unittest.TestCase):
    def test_status_question_calls_the_tool(self):
        agent = DeterministicAgent(fake_registry())
        reply = agent.respond("what is the estate status?")
        self.assertEqual(len(reply["toolCalls"]), 1)
        call = reply["toolCalls"][0]
        self.assertEqual(call["name"], "estate_status")
        self.assertEqual(json.loads(call["result"])["pendingEnvelopes"], 3)

    def test_reply_is_derived_from_the_tool_output(self):
        agent = DeterministicAgent(fake_registry())
        reply = agent.respond("queue status")
        self.assertIn("3 pending envelope", reply["reply"])
        self.assertIn("0.5", reply["reply"])
        self.assertIn("starlight.fleet-allocation.v2", reply["reply"])

    def test_unrelated_question_is_refused_not_guessed(self):
        agent = DeterministicAgent(fake_registry())
        reply = agent.respond("book me a flight to Lisbon")
        self.assertEqual(reply["toolCalls"], [])
        self.assertIn("not wired yet", reply["reply"])
        self.assertNotIn("Lisbon", reply["reply"])

    def test_registry_refuses_an_unknown_tool(self):
        with self.assertRaises(KeyError):
            fake_registry().call("shell", {"cmd": "whoami"})

    def test_there_is_no_shell_tool(self):
        self.assertEqual(builtin_registry().names(), ["estate_status"])

    def test_tool_events_precede_the_message_and_validate(self):
        agent = DeterministicAgent(fake_registry())
        reply = agent.respond("status")
        events = agui.reply_to_events(reply, thread_id="t1", run_id="r1")
        self.assertEqual(agui.validate_stream(events), [])

        kinds = [e["type"] for e in events]
        self.assertLess(kinds.index(agui.EventType.TOOL_CALL_RESULT), kinds.index(agui.EventType.TEXT_MESSAGE_START))
        self.assertEqual(
            [k for k in kinds if k.startswith("TOOL_CALL")],
            [
                agui.EventType.TOOL_CALL_START,
                agui.EventType.TOOL_CALL_ARGS,
                agui.EventType.TOOL_CALL_END,
                agui.EventType.TOOL_CALL_RESULT,
            ],
        )

    def test_tool_result_carries_the_raw_json(self):
        agent = DeterministicAgent(fake_registry())
        events = agui.reply_to_events(agent.respond("status"), thread_id="t1", run_id="r1")
        result = next(e for e in events if e["type"] == agui.EventType.TOOL_CALL_RESULT)
        self.assertEqual(json.loads(result["content"])["pendingByMachine"]["c940"], 2)
        self.assertEqual(result["role"], "tool")

    def test_a_reply_without_tools_still_validates(self):
        events = agui.reply_to_events(
            {"reply": "plain", "mode": "x", "detectedLanguage": "en", "grounding": {}, "toolCalls": []},
            thread_id="t1",
            run_id="r1",
        )
        self.assertEqual(agui.validate_stream(events), [])

    def test_tool_call_without_id_is_rejected(self):
        with self.assertRaises(ValueError):
            agui.tool_call_events({"name": "estate_status"})


class RealToolTests(unittest.TestCase):
    def test_estate_status_returns_the_documented_keys(self):
        result = estate_status()
        for key in ("pendingEnvelopes", "heartbeatAgeHours", "allocationSchema", "allocationUpdated"):
            self.assertIn(key, result)
        self.assertIsInstance(result["pendingEnvelopes"], int)

    def test_estate_status_does_not_raise_when_a_path_is_missing(self):
        self.assertIsInstance(estate_status(), dict)


class AgentCaptureTests(unittest.TestCase):
    """The committed capture came from a real server; keep it honest."""

    def test_agent_capture_is_valid_and_carries_a_tool_result(self):
        evidence = Path(__file__).resolve().parents[2] / "docs" / "evidence" / "agui-agent-20261202.txt"
        self.assertTrue(evidence.exists(), f"missing capture: {evidence}")
        raw = evidence.read_text(encoding="utf-8")
        events = [json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: ")]
        self.assertEqual(agui.validate_stream(events), [])

        result = next(e for e in events if e["type"] == agui.EventType.TOOL_CALL_RESULT)
        payload = json.loads(result["content"])
        self.assertIn("pendingEnvelopes", payload)
        self.assertIn("yogabook", payload["heartbeatAgeHours"])

    def test_capture_prose_is_derived_from_the_tool_payload(self):
        evidence = Path(__file__).resolve().parents[2] / "docs" / "evidence" / "agui-agent-20261202.txt"
        raw = evidence.read_text(encoding="utf-8")
        events = [json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: ")]
        result = next(e for e in events if e["type"] == agui.EventType.TOOL_CALL_RESULT)
        pending = json.loads(result["content"])["pendingEnvelopes"]
        text = "".join(e["delta"] for e in events if e["type"] == agui.EventType.TEXT_MESSAGE_CONTENT)
        self.assertIn(f"{pending} pending envelope", text)


if __name__ == "__main__":
    unittest.main()
