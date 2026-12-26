<p align="center">
  <img src="assets/hero-arasaka.svg" alt="RELIC v4.0 — Arasaka Biochip Program // Engram Runtime" width="100%" />
</p>

<p align="center">
  <a href="README.md">简体中文</a> &nbsp;|&nbsp; <strong>English</strong>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/RELIC-v4.0-ffda38?style=flat-square&labelColor=111110" alt="RELIC v4.0" />
  <img src="https://img.shields.io/badge/Python-3.11+-9dbbff?style=flat-square&labelColor=111110" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/Mode-Pure%20Verbatim-77dfa8?style=flat-square&labelColor=111110" alt="Pure Verbatim" />
  <img src="https://img.shields.io/badge/Ingress-Event%20Stream%20%2F%20Webhook-cfb6ff?style=flat-square&labelColor=111110" alt="Event Stream / Webhook" />
  <img src="https://img.shields.io/badge/UI-Zero--Build%20Dark%20Console-ff8271?style=flat-square&labelColor=111110" alt="Zero-Build Console" />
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

In Night City, **Relic** is an experimental biochip built to house a digitized human consciousness (**Engram**). On your own machine, **Relic v4.0** is a **self-hosted, channel-agnostic pure-verbatim Engram runtime and live decision console**. Import historical transcripts into a local SQLite corpus, connect any standard message event stream or webhook channel, and let Relic reply strictly by **selecting — never inventing — real lines the persona actually said** (plus explicitly enabled stickers), with every turn recorded as a replayable **Decision Trace**.

Every single reply comes verbatim from the original corpus.

See? I am real...

---

## Why Relic v4.0?

| Pillar | What You Get |
| :--- | :--- |
| **Select-Only, Zero Hallucination** | Feeds the deduplicated short-ID corpus directly to the model, then enforces server-side **ID + exact-text dual verification**, 4-way per-room deduplication, and **`6:3:1`** weighted sampling. Invented lines are blocked on the spot. |
| **Live Decision Trace Console** | Watch every incoming event flow through context assembly, candidate selection, dual verification, and multi-bubble delivery receipts in real time — including zero-send **Observe Dry-Run** tracing. |
| **Dual-Track Inference & Harness Board** | Combine an OpenAI-compatible gateway (6-tier fallback chain + 30-minute quota circuit breaker) with optional **ACP Harness** persistent sessions, pinning separate Gate/Reply models and reasoning effort per room. |
| **Stream-Decoupled & Privacy-First** | Built for generic message event streams and webhooks: single-process multi-character runtime, 4-layer identity isolation, zero disk persistence for non-allowlisted rooms, one-click **Global Safety** mute, and a zero-build UI via `./start`. |

---

## Dark Console Live Showcase

> The interactive showcases below feature fictional personas **Johnny Ironhand** and **Adam Scissors**, mirroring Relic v4.0's dark industrial ink console.

### 1. Live Monitor & Dual-Verification Decision Trace

Follow an incoming message from **Context Assembly → Full-Corpus Select → Dual Verify & 6:3:1 → Delivery Receipt**: verified corpus quotes are weighted and picked for natural multi-bubble delivery, while hallucinated text is immediately flagged and truncated.

<p align="center">
  <img src="assets/showcase-monitor-en.svg" alt="Relic v4.0 Dark Console Live Decision Trace — Johnny Ironhand & Adam Scissors" width="100%" />
</p>

### 2. ACP Harness & Per-Room Dual-Model Board

Orchestrate inference engines across characters and rooms from one board: pin local ACP persistent sessions with independent **Gate** and **Reply** models plus **Reasoning Effort** per room, while other rooms seamlessly follow the global default and 6-tier fallback chain.

<p align="center">
  <img src="assets/showcase-harness-en.svg" alt="Relic v4.0 Dark Console ACP Harness & Model Board — Per-Room Dual Models" width="100%" />
</p>

---

## Quick Start & Documentation

Requires Linux or macOS and Python 3.11+ (`./start` bootstraps `.venv` automatically):

```bash
# Launch the web console and all enabled characters (default http://127.0.0.1:18785)
./start

# Headless / remote server mode
./start --no-open

# Run full unit, concurrency, and security regression suite
./start test
```

For full architecture and protocol details, see [README.md](README.md) and [`docs/`](docs/architecture/overview.md).
