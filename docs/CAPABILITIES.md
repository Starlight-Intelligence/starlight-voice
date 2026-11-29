# Capabilities

This file separates real capabilities from planned ones.

## Real Now

| Capability | Status | How to test |
|---|---|---|
| Tauri tray shell builds | working | `cargo build --release -p starlight-voice-tauri` |
| Sidecar health | working | `python -m starlight_voice health` |
| Machine doctor | working | `python -m starlight_voice doctor` |
| Text-mode routing | working | `python -m starlight_voice say "hello"` |
| Deliberation classification | working | `python -m starlight_voice say "think hard about architecture"` |
| Browser-task routing | dry-run | `python -m starlight_voice browser "open docs"` |
| Python tests | working | `python -m pytest sidecar/tests` |
| Benchmark smoke | working | `python benchmarks/run.py --probe router --n 25` |
| Agent CLI inventory | working through `arco` | `arco doctor` |
| Turn engine over WebSocket (null providers) | working | `python dashboard/tests/probe_transport.py http://127.0.0.1:8765` |
| Turn receipts with per-stage timings | working | `%USERPROFILE%\.starlight\voice\sessions\sessions-*.jsonl` |
| Double-clap activation detector (offline) | working | `python sidecar/tests/test_activation.py` |
| Audio space DSP: room, ducking, cues (offline) | working | `node --test dashboard/tests/audio-space.test.mjs` |
| MCP server over the turn engine | working | `python sidecar/tests/test_mcp_server.py` (real stdio client) |
| Tunnel gateway (cloud to local seam) | working | `python sidecar/tests/test_tunnel.py` |

## Installed / Available On This Laptop

| Tool | State | Role |
|---|---|---|
| Python 3.13 | installed | sidecar runtime for now |
| uv | installed | future Python environment manager |
| Rust/Cargo | installed | Tauri shell build |
| Node/npm | installed | global CLI installation |
| PowerShell 7 | installed | Windows scripts |
| Claude Code | installed | deep coding and architecture lane |
| Codex | installed | coding-agent lane |
| OpenCode | installed | alternate coding-agent lane |
| `@arcanea/orchestrator` / `arco` | installed | agent router |
| Gemini CLI | missing | optional additional agent lane |
| browser-use | installed | browser automation runtime, live policy still pending |
| Anthropic SDK | installed | direct Claude provider lane |
| OpenAI SDK | installed | OpenAI/Cerebras-compatible provider lane |
| sounddevice | installed | local audio IO |
| Pipecat | missing | realtime voice pipeline |

## Planned Next

| Capability | Why it matters |
|---|---|
| Real STT/TTS providers behind the engine protocols | `session.py` already defines `SttEngine`/`TtsEngine`; a provider is one class, not a rewrite |
| Rust sidecar process manager | tray owns lifecycle instead of shelling out ad hoc |
| Tray menu | pause, health, quit, settings |
| Global PTT | the actual daily-driver interaction |
| Audio capture/playback | microphone feeding the turn engine's PCM16 contract |
| Pipecat pipeline | provider-neutral realtime voice composition for the live bake-off |
| Microphone wiring for the clap detector | `activation.py` is proven offline; `sounddevice` is not installed on this box |
| Browser-use live sandbox | real web task execution with receipts; package exists, policy and wiring pending |
| MCP client | safe access to SIS/Arcanea/Codex tools |
| Installer | one hidden scheduled task, no boot chaos |

## Non-Negotiable Constraints

- no visible terminal at logon
- no browser at logon
- no secret in Git
- no background process without health, logs, and uninstall
- browser automation requires explicit user intent
- destructive browser or CLI actions require approval policy before execution
