# Multi-lane voice architecture

Advanced architecture guide: which lane runs where, which provider, and how the
operator plugs into the harness estate. Status: engineering direction, not
marketing. Anything priced or latency-numbered that has not been measured here
is marked [UNVERIFIED]. Verified facts carry their source.

Companion docs: `PROVIDER-OPTIONS.md` (the original bake-off), `CAPABILITIES.md`
(what is real now), `session.py` (the spine this guide builds on).

## The principle

`session.py` made providers protocols. A lane is one class implementing
`SttEngine`, `TtsEngine`, or a full speech-to-speech variant in
`voice_engines.py`. Nothing in this guide requires touching the spine: the
approval gate, per-stage metrics, receipts and barge-in apply to every lane
equally, which is what makes lanes comparable instead of a pile of integrations.

## Lane map

| Lane | Runs | Candidate | Why this lane exists |
|---|---|---|---|
| Activation (clap, PTT, wake) | local, always | `activation.py` (built, tested) | The microphone opens on intent. Raw audio never leaves before a trigger |
| Metering, orb, routing decision | local, always | `/ws/audio` (built) | Sub-millisecond truth for the visual, no round trip |
| STT | cloud | xAI STT, Deepgram, Cartesia Ink [UNVERIFIED prices] | The laptop has 1.2 GB free; local STT is not viable on this box |
| Fast ack TTS | cloud | Cartesia Sonic, ElevenLabs Flash [UNVERIFIED] | "On it", "done": speed beats beauty below 300 ms |
| Persona voice | cloud | ElevenLabs or Hume [UNVERIFIED]; xAI TTS exists (verified, `docs.x.ai`: per-character timestamps, custom voices) | One recognizable voice for real replies |
| Speech-to-speech | cloud | xAI S2S (verified: speech-to-speech, SIP phone calls, ephemeral tokens, WebRTC cookbook); OpenAI Realtime; Gemini Live | One socket replaces STT+LLM+TTS for the lowest-latency lane |
| Cloud Jarvis | Cloudflare Workers | Agents SDK + `@cloudflare/voice` (verified from Cloudflare changelog: mic to STT to `onTurn()` model to TTS, with typed `VoiceTurnMetrics` per stage and per-turn terminal outcomes) | The experience that survives the laptop being closed |
| Cloud browser | Cloudflare | Kitesurf (verified: Cloudflare's headless browser for AI agents, on Workers, not a Chromium fork; Apache-2.0 mirror `lexmount/moli`; self-hosted distribution `terry2010/surfbird` with CDP, token auth, MCP tools) | Agent browsing at datacenter latency, for long unattended tasks |
| Local browser | local | browser-use over CDP on an admitted fleet seat | Where policy demands the machine stay in the loop |
| Coding agents | local CLI | claude, codex, opencode, gemini through `arco` (existing fleet map) | Trivial-to-medium work, `fleet.py` routes complexity 1-3 to OpenCode |

## Local versus cloud, decided

Always local, no exceptions:

- Microphone capture, activation, VAD, the meter
- Credentials (Infisical, Bitwarden MCP)
- The operator root and every receipt
- Routing decisions and the approval gate
- The orb, the canvas, the tray

Cloud, because it is genuinely better there:

- STT, TTS and speech-to-speech inference
- Long-running browser sessions (Kitesurf)
- Sessions that outlive a reboot (Durable Object)
- Client-facing endpoints for tenants

Never cloud:

- Raw audio retention beyond the turn
- The second brain. Cloud agents read it through the local MCP, they never host it

## The Jarvis experience can live in Cloudflare. The personal data cannot.

This is the one genuinely new design problem in the stack, so it gets its own
section. The shape:

```
[phone / laptop / tablet]
   |  WebRTC or WebSocket
   v
[Cloudflare Agent, one Durable Object per session]
   |  @cloudflare/voice: mic -> STT -> onTurn(model) -> TTS -> audio
   |  hibernates when idle; VoiceTurnMetrics per turn
   |  tools: Kitesurf (browser), Workers AI (fallback),KV/D1 (tenant state)
   v
[outbound tunnel from the local sidecar]          <-- the seam that needs care
   |  MCP over an authenticated, fail-closed channel
   v
[local tool plane on 127.0.0.1:7317, operator root, memory vault]
```

The seam is the outbound tunnel. The cloud agent cannot reach a home machine;
the home machine must dial out and stay connected (cloudflared or a
WebSocket the sidecar holds open). Rules for it:

1. The tunnel exposes one MCP server, not a shell. Fail-closed allowlist of
   tools, same doctrine as `dashboard/server.py`'s route table.
2. The local side is the authority. The cloud agent requests; the local engine
   still applies the approval gate before anything mutating runs.
3. Every tunneled action writes a receipt to the operator root, same schema as
   every other turn. A cloud turn is not a different class of event.
4. Tunnel down means cloud voice still talks, it just cannot act. Say so out
   loud: "I can hear you, my hands are offline."

## Harness integration

### OpenCode (this harness)

Three shapes, in build order:

1. **Dispatch lane.** Already specified in `fleet.py`: complexity 1-3 to the
   `opencode` binary. The engine's `handoff` response type is the seam; a
   confirmed turn spawns headless `opencode run` and speaks the result.
2. **Voice as MCP.** Ship a `starlight-voice` MCP server exposing
   `turn.run`, `turn.status`, `receipts.tail` over the existing engine. Every
   harness in the estate gets the operator as a tool, which is the estate's
   agent-native doctrine applied to our own product.
3. **Shared governance.** Voice-originated work enqueues through
   starlight-bridge with a done-condition and a priority integer. Nothing the
   voice agent does is invisible work.

### Hermes

Hermes owns the proactive clock: scheduled briefings, health sweeps, research
jobs with heartbeats and dead-output signatures. The operator is Hermes's
mouth: a morning briefing is a Hermes task whose artifact is a short spoken
script the engine turns into audio with the persona lane. The operator never
invents the briefing; it speaks a receipt that exists.

### The Grok layer

Verified against `docs.x.ai` (2026-11-28): xAI ships a complete voice
capability set. Use it as the S2S lane for search-grounded answers, because
the same socket carries X Search and web search as tools. Ephemeral tokens are
designed for browser clients, so a hosted Jarvis can hand a browser a short
lived token instead of a key. Custom voices give the persona a home if
ElevenLabs loses the bake-off. Prices and time-to-first-audio: [UNVERIFIED],
blocked earlier by the provider spend cap; measure before committing.

## MCP stack, current and missing

Configured in this harness today (verified in `~/.config/opencode/opencode.json`):

| Server | Role for the operator |
|---|---|
| starlight-tool-plane (127.0.0.1:7317) | shared read-only memory, bridge queue, estate reads |
| starlight-bridge | `enqueue_task` / `list_tasks`: voice work enters the estate queue |
| starlight-mcp-v4 (Workers) | 42-tool registry, the hosted tool surface |
| starlight-sentinel (Workers) | health watch list; the operator reads fleet health aloud |
| bitwarden | credentials, never a key in the repo |
| jev | decision receipts and policies |
| deck + elgato | Stream Deck and hardware control: the physical operator surface |
| context7 | live grounding, the estate's mandatory pre-task reflex |
| cloudflare docs + agents docs | building the Workers lanes without stale training data |

Missing, in priority order:

1. ~~`starlight-voice` MCP over the turn engine~~ — built: `mcp_server.py`
   exposes `voice_turn`, `voice_status`, `voice_receipts` over stdio, tested
   with a real JSON-RPC client. Register it in harness MCP configs once this
   branch lands in the canonical checkout.
2. Kitesurf MCP for the cloud browser lane
3. ~~The tunnel MCP~~ — built: `tunnel.py` is the local half of the seam, a
   fail-closed HTTP gateway (token-gated, rate-limited, approval gate intact,
   every request receipted). What remains is deployment: a cloudflared
   hostname pointed at it, and a token in Infisical rather than an env var.

## Open items, honestly

- All provider prices and latencies [UNVERIFIED]; the research lanes died on
  the `lab-daily` spend cap and websearch returns 402. Measure before money.
- `sounddevice` is not installed on this box, so the clap detector has no mic.
- The persona voice is undecided; the bake-off (`voice_engines.py`,
  `dashboard/ratings.jsonl`) exists to decide it with ears, not opinions.
- The tunnel seam is designed here but not built. It is the next consequential
  piece of engineering after a real STT/TTS provider.
