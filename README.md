# CPM Drive Mac (v4.1.0)

> *Formerly `MLXLocalSkydive` — v3.0+ migrated the core full-duplex engine from MLX to **MiniCPM-o 5.5** running on **`llama.cpp-omni` Metal**. MLX remains optional via `oMLX` for local `Qwen3-ASR` and 30B VLM background planning.*

**Open-source, 100% local Apple Silicon full-duplex voice & screen desktop agent** — packaged as a signed macOS `.app` bundle (`MLXLocalSkydive.app`) combining a resident **MiniCPM-o 5.5 (`llama.cpp-omni` Metal, `fc_duplex`) Front Mouth**, optional **MLX sidecars** (`oMLX` `Qwen3-ASR-0.6B-8bit` & `30B VLM` planner), a **multi-task `AgentBus` (`max_parallel=2`)**, **persistent SQLite hybrid memory**, **lazy stdio MCP bridge & guarded `claude`/`codex` worktree runner**, a **persistent scheduler**, **background non-focus-stealing `/computer-use` (`cua-driver`)**, **hybrid AX-first + visual zoom grounding**, and **SSRF/injection-guarded web search**.

> Verified on **Apple M3 Max (128 GB unified memory, macOS 27.4)** — **\$0/month, zero cloud APIs required**.

---

## Core Engine vs Optional MLX Sidecars

| Layer | Runtime | Role | Required? |
| --- | --- | --- | --- |
| **Core Full-Duplex Agent** | **`llama.cpp-omni` (Metal)** · `MiniCPM-o 5.5 Q4_K_M` (`-c 32768`, `kv_surgery`, `fc_duplex`) | Live voice duplex, barge-in, 1.0/0.2 FPS screen co-watching, tool calls | **Yes** |
| **Live ASR / Interpreter** | **Optional MLX** (`oMLX :8000` `Qwen3-ASR-0.6B-8bit`) | Rolling co-watch media transcript & Simultaneous Interpreter (`⌥T`) | Optional |
| **Background VLM Planner** | **Optional MLX** (`oMLX :8000` 30B VLM) or any OpenAI-compatible API (`SKYDIVE_PLANNER_API_URL`) | Multi-step background planning & visual zoom grounding | Optional |

---

## What's New in v4.1.0

- **Modular Architecture**: Split the monolithic orchestrator into focused modules — `skydive/api_models.py`, `skydive/api_routes.py`, `skydive/interpreter.py`, and `skydive/permissions.py` (shrinking `skydive/orchestrator.py` from `2,493 → 1,669` lines).
- **Portable Config & Zero Hardcoded Paths**: Replaced machine-specific paths with `tomllib`-loaded `~/.skydive/config.toml` + `SKYDIVE_*` env vars and `Path.home()`-relative fallbacks (`0` hardcoded user paths across `skydive/` and `scripts/run_engine.sh`).
- **Environment Doctor (`scripts/doctor.py`)**: One-command check (`--json` supported) for Python, core packages, `llama-omni-server`, `MiniCPM-o-5_5-Q4_K_M.gguf`, `ffmpeg`, optional `oMLX` / `cua-driver` / coding CLIs, and read-only macOS privacy permissions.
- **Permissions Preflight & Deep-Links**: Read-only `CGPreflightScreenCaptureAccess`, `AXIsProcessTrusted`, and `AVCaptureDevice.authorizationStatusForMediaType:` checks (never hangs on headless prompts) surfaced in a Topbar 3-dot **Permissions Strip** (`Mic`, `Screen`, `AX`) with whitelisted System Settings deep-links (`GET /api/permissions`, `POST /api/permissions/open`).
- **Eco Idle Mode (`1.0 → 0.2 FPS`)**: Toggleable Topbar pill (`POST /api/eco`) that throttles live JPEG vision encoding after `30s` idle and wakes instantaneously on speech energy, active tools, interpreter mode, or background tasks.
- **Live Mini-Viewport (`Tasks` & Right Inspector)**: Streams `<=360px` Vault-redacted JPEG thumbnails (`bus_viewport` WS / `GET /api/bus/viewport`) with `Background · Zero Focus Steal` badge, step log trail, and `Pause / Resume / Take Over` controls — keeping `/api/state` polling lean.
- **Resilient Simultaneous Interpreter & Transcript Export**: Adds `1×` fast ASR retry (`150 ms`), non-blocking WS `warning` toast events, and a rolling `500`-entry transcript buffer exportable as JSON or Markdown (`GET /api/interpreter/transcript?format=markdown`, VoiceBar `Export .md` button).
- **Accurate Web Search Timing**: `web_search()` and `fetch_web_page()` now report exact `elapsed_ms` on both success and error paths.

---

## Apple Silicon RAM-Tier Compatibility

| Unified Memory | Recommended Setup | Notes |
| --- | --- | --- |
| **16 GB** | Core `MiniCPM-o 5.5 Q4_K_M` (`llama.cpp-omni` Metal) + **Eco Mode ON** + optional external API planner (`SKYDIVE_PLANNER_API_URL`) | Best paired with `SKYDIVE_FOREGROUND_LEAN=1` (6 tools) to keep memory headroom tight. |
| **24–32 GB** | Core `MiniCPM-o 5.5 Q4_K_M` + optional local MLX `oMLX` `Qwen3-ASR-0.6B-8bit` | Enables Dual-Channel Co-Watching and Live Simultaneous Interpreter (`⌥T`) offline. |
| **64–128 GB** | Full resident `MiniCPM-o 5.5` (`-c 32768`, `kv_surgery`) + optional local MLX 30B VLM planner on `oMLX :8000` | Zero-cloud configuration tested end-to-end on M3 Max 128 GB (`10/10` E2E pass). |

---

## Architecture

```text
User Mic (16 kHz, AEC + Leak Gate) ──┐
                                     ├─► MiniCPM-o 5.5 (Q4_K_M, llama.cpp-omni Metal, -c 32768, kv_surgery)
ScreenCaptureKit (1.0 / 0.2 FPS Eco) ┘      │   duplex voice · barge-in · 60-Unit Pulse UI
System Audio (16 kHz, isolated) ──► [opt. MLX oMLX Qwen3-ASR] ──► MediaContext / Interpreter (⌥T + .md export)
                                            │
        ┌───────────────────────────────────┼──────────────────────────────────────┐
        ▼                                   ▼                                      ▼
  Tier 0 Reflex (~300ms)       AgentBus (max_parallel=2)              cua-driver (background)
  Open Calculator / stop       Planner VLM · MCP · Scheduler          AX #N tokens · no focus steal
                               Live Mini-Viewport + Vault redact      + JPEG/Zoom VLM fallback
```

### Core Capabilities
- **Dark Liquid Glass Workspace & Living Orb (`skydive/ui/*`, `hud/Sources/OrbView.swift`)**: `Cyber` / `Nebula` 3-pane workspace (`Live`, `Tasks`, `Memory`, `Capabilities`, `Automation`, collapsible Right Inspector) inside a transparent `WKWebView`, paired with a `68 pt` stealth optical-glass Orb (`⌥O` toggle).
- **Persistent Hybrid Memory (`skydive/memory_store.py`)**: `~/.skydive/memory.db` (`0700`/`0600`) with FTS5 BM25 + char bigram/trigram cosine hybrid search (EN/ZH), automatic secret redaction, and profile injection.
- **Lazy Stdio MCP Bridge & Coding Runner (`skydive/mcp_bridge.py`)**: JSON-RPC 2.0 client loading `~/.skydive/mcp_servers.json` with `TaintTracker` sanitization, plus Tier 3-gated `claude`/`codex` worktree delegation.
- **Hard Safety Guardrails (`safety.py`, `injection_guard.py`, `verifier.py`, `clipboard_ax.py`)**: `Esc` / `⌘⇧.` kill-switch, `TakeoverMonitor` atomic `runGeneration`, 14-Vault compositor & URL privacy curtain, `ScreenInstructionDetector` + `TaintTracker`, SSRF guard with strict TLS, and `sharingType = .none` stealth windows.

---

## Verified v4.1.0 Test & E2E Results (`Apple M3 Max · 128 GB · macOS 27.4`)

- **Unit Tests**: **`73/73 OK`** (`2.94 s`, `SKYDIVE_AUTO_WARM=0 .venv/bin/python -m unittest discover -s tests -v`)
- **Path Hygiene**: **`0` matches** for hardcoded user home paths across `skydive/` and `scripts/run_engine.sh`
- **Doctor Check**: **`ok: true`**, `missing_core: []`, `permissions.all_granted: true`
- **Live 10-Suite E2E**: **`10/10 PASSED`** (`40 s`) — raw JSON: [`benchmarks/e2e_v410_report.json`](benchmarks/e2e_v410_report.json)

| Suite | Metric | Measured Result |
| --- | --- | --- |
| **1. Health & Capabilities** | Version / Omni init / Tools | `4.1.0` · `5,037.6 ms` · `26` full (`6` lean) · `claude`, `codex` |
| **2. Reflex & Safety** | `Open Calculator` / Kill · Pause · Tier 3 | `301.3 ms` · `403` / `403` / `403` |
| **3. Memory & Redaction** | FTS5 hybrid EN / ZH · secret masking | `en=0.9988` · `zh=0.6885` · redacted |
| **4. Scheduler** | Live WS reminder fire & one-shot disable | `fired=true` in `2.43 s` |
| **5. MCP & Injection** | Stdio echo call / taint detection | `0.2 ms` · `injection_blocked=true` (`tainted_delta=1`) |
| **6. `cua-driver` & Web** | Apps / capture / zoom / Bing EN · ZH / fetch | `18` apps · `451.9 ms` / `54.1 ms` · `383.6 ms` / `411.4 ms` / `1,357.3 ms` · SSRF blocked |
| **7. `AgentBus` + VLM** | 2-step background web research task | `completed` in `4.03 s` |
| **8. `MiniCPM-o 5.5`** | Typed duplex (`7×8`) / Interpreter (`Tingting`) | `6.53 s` (`2.24 s` audio) / `3` utts, `4.71 s` audio, `first_audio=5.01 s`, `0` ZH leak |
| **9. UI DOM & Logs** | v4.1 routes + DOM + bridge log hygiene | All `200 OK` · `0` tracebacks · `0` WS errors |
| **10. Clean State** | Safety reset + protected services | Clean · `:8000` / `:8765` / `:8790` up |

---

## Quick Start

```bash
# 1. Check runtime dependencies & macOS permissions
.venv/bin/python scripts/doctor.py

# 2. Run unit tests (73/73)
SKYDIVE_AUTO_WARM=0 .venv/bin/python -m unittest discover -s tests -v

# 3. Build & sign MLXLocalSkydive.app (v4.1.0)
bash hud/build_app.sh

# 4. Launch app (starts local bridge :8798 + MiniCPM-o 5.5 :19095)
open ./MLXLocalSkydive.app

# 5. Run live 10-suite E2E regression (quit .app first to avoid speaker playback)
.venv/bin/python scripts/run_v4_e2e.py
```

### Optional Configuration (`~/.skydive/config.toml` or Environment Variables)
- `SKYDIVE_OMNI_BIN`, `SKYDIVE_OMNI_MODEL`, `CUA_DRIVER_BIN`, `SKYDIVE_DATA_DIR`
- `SKYDIVE_PLANNER_API_URL`, `SKYDIVE_PLANNER_API_KEY`, `SKYDIVE_PLANNER_MODEL`
- `SKYDIVE_FOREGROUND_LEAN=1` (`6` tools vs `26`)
- `TAVILY_API_KEY` or `BRAVE_API_KEY` (upgrades `web_search` above zero-key Bing RSS)
- Global hotkeys: `⌥O` (Orb / Workspace), `⌥T` (Simultaneous Interpreter), `Esc` / `⌘⇧.` (Emergency Kill-Switch)

---

## Repository Structure

```text
cpm-drive-mac/                # local clone/bundle target retains skydive/ & MLXLocalSkydive.app
├── skydive/
│   ├── orchestrator.py       # Single-core duplex orchestrator (1,669 lines)
│   ├── api_models.py         # Pydantic request schemas
│   ├── api_routes.py         # FastAPI REST & WebSocket routes (v4.1.0, 45 routes)
│   ├── interpreter.py        # Simultaneous interpreter mixin, ASR retry & .md export
│   ├── permissions.py        # Read-only macOS permission checks & Settings deep-links
│   ├── config.py             # TOML + env portable configuration & Eco mode settings
│   ├── agent_bus.py          # Multi-task AgentBus, CycleDetector & viewport thumbnails
│   ├── planner_worker.py     # Async VLM planner, zoom grounding & mini-viewport capture
│   ├── minicpm_core.py       # MiniCPM-o 5.5 fc_duplex client & llama-omni-server manager
│   ├── memory_store.py       # SQLite FTS5 + n-gram cosine hybrid memory w/ redaction
│   ├── mcp_bridge.py         # Lazy stdio MCP client & guarded claude/codex runner
│   ├── scheduler.py          # Persistent 1.0s task/reminder daemon
│   ├── cua_bridge.py         # Background non-focus-stealing cua-driver bridge
│   ├── web_search.py         # SSRF/TLS/injection-guarded search & fetch w/ elapsed_ms
│   ├── media_context.py      # Rolling co-watch media transcript buffer
│   ├── safety.py             # KillSwitch, TakeoverMonitor, Vault curtain & Tier gates
│   ├── injection_guard.py    # ScreenInstructionDetector & TaintTracker
│   ├── verifier.py           # Post-action verifier & CAPTCHA/2FA blocker detection
│   ├── screen_capture.py     # AsyncFrameSlot & dHash incremental capture
│   ├── clipboard_ax.py       # Dual-AX & lossless clipboard helper wrapper
│   ├── proactive.py          # standalone_event milestone coordinator
│   ├── reflex.py             # Tier 0 zero-AI reflex grammar
│   └── ui/                   # Zero-bundler Dark Liquid Glass UI (index.html, styles.css, views.js, app.js)
├── hud/                      # Native Swift/AppKit HUD, OrbView, DuplexAudioEngine, SystemAudioCapture, SessionComet
├── scripts/                  # doctor.py, run_engine.sh, run_v4_e2e.py, run_v35_benchmarks.py
├── benchmarks/               # e2e_v410_report.json, e2e_v401_report.json, skydive_v35_benchmarks.json
├── tests/                    # Unit tests (test_core.py, test_v4.py — 73/73 passing)
├── pyproject.toml            # Package metadata (v4.1.0) + optional mlx extra
├── requirements.txt          # Minimal core runtime requirements
└── LICENSE                   # MIT
```

## License

MIT © 2026 [@vanchYe](https://x.com/vanchYe)
