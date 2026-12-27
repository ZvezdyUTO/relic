<p align="center">
  <img src="assets/hero-arasaka.svg" alt="RELIC v4.0 — Arasaka Biochip Program // Engram Runtime" width="100%" />
</p>

<p align="center">
  <a href="README.md">简体中文</a> &nbsp;|&nbsp; <strong>English</strong>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/RELIC-v4.0-ffda38?style=flat-square&labelColor=111110" alt="RELIC v4.0" />
  <img src="https://img.shields.io/badge/Python-3.11+-9dbbff?style=flat-square&labelColor=111110" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/Style-Pure%20Verbatim-77dfa8?style=flat-square&labelColor=111110" alt="Pure Verbatim" />
  <img src="https://img.shields.io/badge/Self--Hosted-Local%20First-cfb6ff?style=flat-square&labelColor=111110" alt="Local First" />
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-c4c3ba?style=flat-square&labelColor=111110" alt="MIT License" /></a>
</p>

<p align="center">
  <strong>"Secure Your Soul." — Arasaka Relic Biochip Program</strong><br />
  <em>"A thing of beauty — I know — will never fade away."</em>
</p>

---

> *"They say when you die, nothing remains. Arasaka says scan your neural pathways onto a biochip and live forever in Mikoshi — even if it's only a loop of who you once were."*
>
> *"Wake up, samurai."*

**Relic v4.0** is a **self-hosted pure-verbatim chatbot and visual console** running on your own machine.

No matter how carefully you prompt a chatbot, it always reeks of that unmistakable **"AI smell."**
If it always ends up sounding like a malfunctioning bot anyway — **why not just distill one of your chat buddies straight into the chip instead?**

Pour in someone's real chat archive and hook up your message stream. Relic **never invents a single word** — the model only reads the room from behind the glass, pulling out the most fitting fragments the person actually left behind (stickers included) and firing them back in their own cadence.

Misty knew. Misty always knows... Hitting the big leagues, up to our necks in juicy contracts... It'll be all right, V. You'll see.

Every single word it speaks is something they really said.

*It doesn’t matter who I am...*

*See? I’m real.*

---

## Live Dark Console Recording

### 1. Live Monitor: Watch Every Verbatim Reply Get Picked

Every incoming message expands into a visual decision flow on the right: verify each candidate against real historical lines, filter repeats, and deliver the winning quotes. Click any step to inspect the details.

<p align="center">
  <img src="assets/demo-monitor.gif" alt="Relic v4.0 Real Dark Console Recording — Live Monitor & Verbatim Verification" width="100%" />
</p>

### 2. Multi-Character & Per-Room Model Board

Assign different models to different rooms right from one board — keep key rooms on stronger models while others follow the global default, taking effect immediately with no restart.

<p align="center">
  <img src="assets/demo-harness.gif" alt="Relic v4.0 Real Dark Console Recording — Multi-Character & Per-Room Model Board" width="100%" />
</p>

---

## Architecture

### 1. System Overview & Module Layout

Relic runs as a **single-process, multi-character** runtime organized with strict one-way dependencies across four core areas, anchored by a zero-dependency `relic.domain` layer for domain models and extension contracts:

<p align="center">
  <img src="assets/architecture.svg" alt="Relic v4.0 System Architecture & Four-Layer Module Layout" width="100%" />
</p>

- **Channel & Platform Layer (`relic.platforms`)**: Normalizes standard event streams, Generic Webhooks, and other messaging protocols into unified inbound events and outbound senders. Adding a new channel only requires implementing a platform driver without touching core logic.
- **Runtime & Local Storage (`relic.runtime` + `relic.storage`)**: Hosts multiple characters inside a single event loop with per-room arrival-order scheduling, batching, rate limiting, and shutdown gates. All persistence stays local in SQLite (WAL) and per-character directories — no external database or message queue required.
- **Decision Pipeline & Inference Routing (`relic.pipeline` + `relic.providers`)**: Builds deduplicated verbatim corpora and persona memories offline; runs full-corpus select-only decisioning online through a unified gateway routing to OpenAI-compatible APIs or an optional multi-ACP Harness process pool.
- **Observability & Web Console (`relic.observability` + `relic.web` / `relic.cli`)**: Delivers end-to-end Decision Traces, live SSE event streams, and a zero-build native Web Console for single-command `./start` self-hosting.

---

### 2. Core Algorithm: Full-Corpus Select-Only

Instead of asking an LLM to roleplay and improvise lines, Relic turns persona fidelity into **verbatim selection from real historical quotes**:

<p align="center">
  <img src="assets/pipeline.svg" alt="Full-Corpus Select-Only Core Algorithm Pipeline" width="100%" />
</p>

- **Offline Corpus Indexing**: Parses multi-format chat archives into a deduplicated verbatim catalog with stable short IDs (`1..N`), an allowlisted sticker catalog (`E1..EM`), and a structured persona memory profile.
- **Online Selection & Dual Verification**: Skips online keyword pre-filtering and feeds the full deduplicated corpus into the model context so the model picks candidates in `ID: original line` format. The server enforces **ID + exact-text dual verification** on every line — matched lines are backfilled verbatim from the database, while any mismatch (fabrication or hallucination) is dropped immediately and truncates the rest of that candidate.
- **Deduplication, Weighted Sampling & Pre-Send Re-Check**: Applies independent 4-way per-room deduplication (trigger quote, recent text, recent stickers, in-flight sends), runs weighted sampling across valid candidates, and performs a final locked database verification and concurrency reservation before human-paced multi-bubble delivery.
- **Model Capability Dependency**: Because context comprehension and full-corpus quote selection rely entirely on the LLM, **this strategy benefits significantly from a strong primary model with solid long-context comprehension — especially as a character's corpus grows**.

---

### 3. Inference Architecture: Static/Dynamic Assembly & Multi-Harness Routing

To balance full-corpus inference cost, multi-channel ingress, and production reliability, the model layer centers on **static/dynamic prompt splitting** and **multi-Harness routing**:

<p align="center">
  <img src="assets/routing-harness.svg" alt="Static/Dynamic Context Assembly & Multi-Harness Inference Routing" width="100%" />
</p>

- **Static / Dynamic Prompt Assembly**: The decision layer emits a unified inference request that freezes character rules, full verbatim corpus, and sticker allowlist into a fingerprinted **static prefix** (maximizing cross-room prefix caching), while placing the current turn, recent dialogue, images, and per-room dedup list in the **dynamic suffix**.
- **Multi-ACP Harness Persistent Session Pool**: The unified inference contract supports both OpenAI-compatible gateways and an optional ACP Harness process pool (disabled by default; runs inside an isolated empty temp directory and rejects unauthorized tool calls at the protocol layer). Local `state.db` remains the source of truth, maintaining persistent sessions per `(room, harness)`: consecutive turns on the same harness send incremental dialogue and updates to the deduplication list, while switching harnesses automatically replays corpus and recent context seamlessly.
- **Lightweight Gate & 6-Tier Fallback**: Proactive replies can pass through a low-cost, corpus-free gate first; if the primary model times out, errors, yields zero valid candidates, or trips the 30-minute quota circuit breaker, Relic falls back sequentially across `Primary → Fast → Backup → Relay → Local Match → Random Original (direct only)`.

---

### 4. Engineering Boundaries & AI-Friendly Development

- **AI-Friendly Four-Layer Documentation**: Engineering context is organized in four layers so both humans and AI agents stay aligned — root [AGENTS.md](AGENTS.md) (symlinked as `CLAUDE.md`) defines repo overview and cross-layer invariants, module-level `AGENTS.md` enforces local dependency boundaries, `.agents/skills/` captures workflows for migrations, platforms, pipeline, troubleshooting, and doc sync, and [docs/](docs/architecture/overview.md) serves as the single source of truth, mechanically verified by `python3 scripts/check_docs.py` and the test suite.
- **Isolation, Concurrency & Observability Guardrails**: Multiple characters share one process with 4-layer identity isolation (per-character directories, permanent platform/account binding, event-level `self_id` filtering, and `(chat, mid)` composite keys); non-allowlisted rooms leave zero messages or logs on disk; per-room arrival-order state machines guarantee direct mentions preempt proactive turns and stop commands take effect immediately; end-to-end Decision Traces support full replay and zero-send observe dry-runs.

> Deep dive: [Architecture Overview](docs/architecture/overview.md) · [Pipeline & Observability](docs/architecture/pipeline-and-observability.md) · [Runtime & Concurrency](docs/architecture/runtime-and-concurrency.md) · [Contracts & Protocols](docs/protocol/contracts.md)

---

## Quick Start & Common Commands

Requires Linux or macOS and Python 3.11+ (`./start` bootstraps `.venv` and installs dependencies automatically):

```bash
# Launch the Web Console and all enabled characters (default http://127.0.0.1:18785)
./start

# Headless / remote server startup
./start --no-open

# Run full unit, concurrency, and security regression test suite
./start test

# Run explicit SQLite schema & settings version migration check
./start migrate

# Bulk-import large chat archives via CLI
./start import <bot_id> /path/to/chat.jsonl --speaker "user:12345678"

# Distill / refresh a character's persona memory profile
./start profile <bot_id> --samples 480
```
