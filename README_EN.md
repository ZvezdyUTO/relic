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
If it can never convincingly fake being human — **why not just distill a real person straight into the chip instead?**

Pour in someone's real chat archive and hook up your message stream. Relic **never invents a single word** — the model only reads the room from behind the glass, pulling out the most fitting fragments the person actually left behind (stickers included) and firing them back in their own cadence.

**An AI mind wearing a real person's voice.** Half human, half digital séance — it wipes out the AI slop completely, leaving behind an uncanny, darkly funny charm that feels just a little too familiar.

After all, every single word it speaks is something they really said.

*See? I am real...*

---

## Why It's Fun

| Highlight | What It Feels Like |
| :--- | :--- |
| **Zero "AI Smell" — Distilled from Real Lines** | The AI **only selects, never writes**. If the model ever tries to make up a line on its own, Relic blocks it on the spot. |
| **Half-Human, Half-Machine Comedy** | An AI brain piloting a real person's archive of quotes and stickers — avoiding recent repeats and firing multi-bubble replies with uncanny comedic timing. |
| **Replay How Every Reply Happened** | Open the Live Monitor to see what context it saw, which real quotes were shortlisted, what hallucination got blocked, and what went out. |
| **Easy Multi-Persona & Room Control** | Run multiple personas from one dashboard, pick different models per room, test quietly with zero-send **Observe Dry-Run**, or hit **Global Safety** to mute everything in one click. |
| **Local & Private** | Runs locally in your browser; rooms outside your allowlist leave zero messages on disk. |

---

## Live Dark Console Recording

> Recorded directly from Relic v4.0's real dark-mode console using fictional personas **Johnny Ironhand** and **Adam Scissors**.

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

## Quick Start & Documentation

Requires Linux or macOS and Python 3.11+ (`./start` sets up the environment automatically):

```bash
# Launch the web console and all enabled characters (default http://127.0.0.1:18785)
./start

# Headless / remote server mode
./start --no-open
```

For full architecture and protocol documentation, see [README.md](README.md) and [`docs/`](docs/architecture/overview.md).
