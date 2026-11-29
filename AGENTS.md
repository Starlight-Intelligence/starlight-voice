# AGENTS.md — Starlight Voice

Repository contract for any harness working in this checkout. Read this before
the first write. It exists because the estate commit gate refuses a repo with no
instruction source, and because this repo has three surfaces that are easy to
confuse with each other.

## What this repo is

The personal voice operator: a Tauri tray shell, a Python sidecar, and three web
surfaces served from one localhost origin. `docs/CAPABILITIES.md` is the honest
list of what works; `docs/PLAN.md` is the build order. Neither is a marketing
document. Keep them true in the same commit that changes the truth.

## Layout

| Path | Role |
|---|---|
| `tauri/` | Rust tray shell. Not built by default; `cargo build --release -p starlight-voice-tauri` |
| `sidecar/src/starlight_voice/` | Python runtime: turn engine (`session.py`), MCP surface (`mcp_server.py`), tunnel gateway (`tunnel.py`), cognition router, dispatch, browser adapter, audio contract, activation |
| `sidecar/tests/` | Tests. Synthesized signals only; no microphone, no network |
| `dashboard/server.py` | stdlib server. Holds the fail-closed route allowlist and the redirect table |
| `dashboard/app.py` | ASGI transport (FastAPI + uvicorn). Imports the route tables from `server.py` |
| `dashboard/voice/` | The voice surface: mic-reactive signal core, guided turns, keyboard PTT |
| `site/` | Landing page, static, no build step |
| `docs/` | Spec, plan, capabilities, flows, provider options, multi-lane architecture (`MULTI-LANE-VOICE.md`) |

## Commands that must pass

```powershell
$env:PYTHONPATH = "sidecar/src"
python sidecar/tests/test_activation.py          # activation detector, 7 checks
python sidecar/tests/test_session.py              # turn engine, 9 checks
python sidecar/tests/test_mcp_server.py           # MCP surface, 4 checks (real stdio client)
python sidecar/tests/test_tunnel.py               # tunnel gateway, 6 checks (real HTTP)
node --test dashboard/tests/audio-space.test.mjs  # audio space, 9 checks
python -m uvicorn dashboard.app:app --host 127.0.0.1 --port 8765
python dashboard/tests/probe_transport.py http://127.0.0.1:8765   # routes + WS meter + one turn
```

A change to routing, the transport, or activation is not done until the probe
exits 0. The probe synthesizes its own audio; a real microphone is never needed
to prove the socket path works.

## Route contract

One origin, one allowlist, one definition (`dashboard/server.py: STATIC` and
`REDIRECTS`). Canonical paths:

```
/            landing            /console   operator console
/voice/      voice surface      /status    machine-readable state
/healthz     liveness           /ws/audio  WebSocket meter (ASGI transport only)
```

`/voice`, `/dashboard`, `/dashboard/` and `/operator` are 301 redirects, never
404s. A 404 on any of them reads to the user as "the operator is down". Adding a
route means adding it to `STATIC`, not to a second table.

## Boundaries

- Audio capture, activation and routing stay local. No raw audio leaves the
  machine before an activation fires.
- The microphone is never opened implicitly. Ambient modes are opt-in, show
  state on the orb, and switch off when a call is active.
- Browser execution goes through `sidecar/.../browser.py` in dry-run until a
  policy layer with explicit user intent exists. No hosted browser provider
  without logs and confirmation.
- No secret in Git. Provider keys live in `.env.local` (gitignored) or Infisical.
- No background process without a heartbeat, a log and an uninstall path.

## Working here

- One branch or worktree per harness. Do not write into another harness's
  checked-out branch; a `wip: pre-reboot checkpoint (ASPH)` commit at HEAD means
  the branch is parked, not live.
- The estate commit gate (`starlight-ops`) requires an active claim referencing
  this file. Claim before committing, with the exact paths you touched.
- WebAudio and DSP changes must keep the contract in `audio_contract.py`
  (48 kHz, mono, signed PCM16). Do not introduce a second sample-rate contract.
