# J.A.R.V.I.S

**A personal, voice-first AI assistant for Windows that hears you, sees your screen, acts on your laptop and accounts, and asks before it does anything you can't undo.**

![JARVIS HUD](JARVIS%20Custom%20Hood.jpg)

JARVIS runs as one Python process on a normal laptop (Intel i5-1135G7, no GPU). You talk to it through a headset, the laptop mic, a browser HUD or a private Discord bot, in English, Urdu or Hindi. It answers out loud in about a second, remembers past conversations, and uses more than 100 tools: Gmail, Calendar, Drive, iCloud, Spotify, GitHub, Slack, Outlook, WhatsApp Desktop, files, apps, clicking and typing on screen. An optional cloud layer keeps it reachable on Discord when the laptop is off.

> Full installation and configuration guide: **[docs/SETUP.md](docs/SETUP.md)**

---

## Why this project matters

Most "AI assistant" demos are a chat box wrapped around one LLM call. They break in exactly the places a real daily-use assistant has to survive:

| The real-world problem | What usually happens | What JARVIS does |
|---|---|---|
| **Latency.** A voice assistant that takes 3+ seconds to start speaking feels broken. | Record, transcribe, think, synthesise, one after the other. | Streams the whole turn through **Gemini Live**. The first spoken word arrives in **~0.85 s**, and you can talk over it. |
| **Outages and free-tier quotas.** Free LLM APIs regularly return 429/503. | The request hangs or fails. | A **model fallback chain** rests a failing model and moves on. During a real Gemini outage, replies dropped from **47–120 s to a median of ~2.1 s**. |
| **Acting on a guess.** LLMs say "Done!" when nothing happened, or send the email you only mentioned. | The action runs on the model's word. | **Code-enforced confirmation.** Risky tools run only after a *separate* "yes" from you, with exactly the details you were shown. "Waiting for confirmation" is reported as *not done*. |
| **Token cost and tool confusion.** Sending 100+ tool schemas on every turn costs ~10k tokens and confuses the model. | Every tool on every request. | **Per-message tool selection**: ~900 tokens instead of ~10,000 for a Spotify question, and the right tool was picked **8/8 times vs 7/8**. |
| **Privacy.** Screen and voice data are sensitive. | Everything goes to the cloud. | Wake word, OCR, memory and the fallback STT/TTS run **locally**. Password-manager and banking windows are never read, shown or clicked. |

The result is something closer to a dependable personal operating layer than a chatbot: low latency, fault-tolerant, multilingual, and conservative about side effects.

---

## Performance at a glance

All numbers were **measured on the development laptop** (i5-1135G7, CPU only, home Wi-Fi) while building the project. They are engineering measurements from real sessions and targeted tests, not a formal benchmark. Network conditions and Google's load change them.

### Latency

| Path | Before / alternative | JARVIS | Gain |
|---|---|---|---|
| Voice: end of your sentence → first spoken word | Classic STT → LLM → TTS: **~2.5–3.5 s** | Gemini Live: **~0.85 s** (plain answer), **~2–2.4 s** when a tool runs | **~2.5–3× faster** |
| Discord call: JARVIS speaks after you join | – | **~1 s** | – |
| Brain reply while the primary model was overloaded (503) | Single model with SDK retries: **47–120 s** | Fallback chain: **median ~2.1 s** | **~20–50× faster** |
| Next request after a broken primary model is rested | – | **0.82 s** | – |
| Read the full screen (OCR, 1080p) | easyocr: **~13 s** | Windows built-in OCR: **~0.3 s** | **~40× faster** |
| "What's on my screen?" | Local moondream2 vision model: **~65–70 s** | Answered from OCR text + window title | **seconds instead of a minute** |
| "Click *Sign in*" (text on screen) | – | **~0.5 s** (OCR locates and clicks) | – |
| "Click the gear icon" (no text) | – | **~2–5 s** (Gemini locates it on a screenshot) | – |
| Speech-to-text (cloud) | – | Gemini **~1.5–2.5 s**; local Whisper takes over after 6 s | – |
| Live voice unavailable → fallback to classic voice | – | gives up after **~4 s** and answers anyway | – |
| OpenRouter backup brain | – | **3.0 s** plain reply, **1.6 s** tool call | – |
| Screenshot + change detection | – | **~0.05–0.09 s** every 2 s | negligible CPU |
| Startup cost of vision | – | **+0.35 s** (models load lazily) | – |

### Accuracy and reliability

| What was tested | Result |
|---|---|
| Right tool chosen, focused tool set vs all 101 tools | **8/8** vs **7/8** (with all tools it answered "what's on my screen?" without looking) |
| Tokens per request with tool selection | **~80–90% fewer** (Spotify question: ~900 tokens vs ~10,000) |
| Concurrent OCR reads (20 reads from 4 threads) | **0 errors** after serialising OCR access (was failing intermittently) |
| Copying small text from the screen ("INV-20391") | Full-screen OCR misread it as `'NV-20391`; a cropped 2× re-read before copying gets it **exactly right** |
| Click by text / nth match / risky click / icon by vision | All passed on a test window: text click in 0.55 s, icon click in 4.5 s, "Delete account" held for confirmation |
| Confirmation rail | The model's own `confirmed=true` is **ignored**; an approved action runs **exactly once**; a stale "yes" after a subject change approves nothing |
| Language following | Live voice with an all-Urdu history: English, English, Urdu, English questions → **English, English, Urdu, English** replies |
| Discord call audio | Stress test with 400 irregular audio bursts: **0 errors**, every frame exactly 3,840 bytes |
| Focusing a background window before typing | **3/3** successful pastes into Chrome from the background |
| WhatsApp house rules (one recipient, no bulk, no auto-reply) | All rules held against a simulated WhatsApp window. *Not yet tested at scale on the real app.* |

### Honest caveats

- **Tool selection did not make Gemini replies faster** (median 2.15 s vs 2.06 s). Its value is accuracy, token headroom on free tiers, and making Groq usable as a fallback (Groq's free tier can't fit a 12k-token request).
- Accuracy figures come from small, targeted test sets, not large benchmarks.
- Gemini TTS (the consistent "Charon" voice outside Live) takes ~3.5 s per sentence; local Piper is the faster fallback.
- In Live mode your voice streams to Google for the length of the conversation (only after a wake word).

---

## What it can do

| Area | Capabilities |
|---|---|
| **Voice** | Wake words "Hey Jarvis", "Jarvis", "Jay", "Hey Jay"; Gemini Live streaming conversation with barge-in; every mic at once (headset + laptop + Discord call); English, Urdu and Hindi |
| **Brain** | Gemini (free tier) through an OpenAI-compatible client; automatic fallback to other Gemini models, Groq and OpenRouter; `python main.py brain <preset>` to switch |
| **Memory** | ChromaDB vector store for long-term recall plus a short-term window; the same memory whichever model is active |
| **Google** | Gmail, Calendar, Drive, Photos, Contacts and Tasks across three accounts |
| **Apple iCloud** | Mail (IMAP/SMTP), Calendar (CalDAV), Contacts (CardDAV) |
| **Productivity** | Spotify, GitHub, Slack, Microsoft 365 / Outlook, weather |
| **Screen** | Capture + change detection, Windows OCR, Gemini vision, continuous "look at my screen" in Live mode |
| **Laptop control** | Open apps and shortcuts, media control (YouTube, Netflix, Spotify), typing into a named window, click / scroll / copy, files (read Word, PDF, notebooks; create and move, never delete), volume, brightness, lock, sleep, routines |
| **WhatsApp** | One approved message or call at a time through the official desktop app; never bulk, never auto-reply |
| **Interfaces** | Iron-Man-style live HUD at `http://localhost:8080`, classic chat page, private Discord bot with two-way voice calls and screen share, phone alerts (ntfy / Twilio) |
| **Cloud** | Always-on Railway service + Upstash Redis queue; answers on Discord while the laptop is off, queues laptop tasks until it's back |

---

## Architecture

```
                 ┌──────────────────────── main.py (one process) ────────────────────────┐
  Headset / mic ─▶│ voice/  wake word ─▶ Gemini Live (stream) ─┐                            │
                 │         or STT ─▶ brain ─▶ TTS             │                            │
  Browser HUD ──▶│ interfaces/web_ui  (FastAPI + WebSocket)   ├─▶ core/brain.py            │
  Discord ──────▶│ interfaces/discord (text, calls, screen)   │     │                      │
                 │                                             │   core/llm.py  ── fallback chain:
                 │                                             │     Gemini ▸ Gemini ▸ Groq ▸ OpenRouter
                 │                                             │   core/guard.py ── confirmation,
                 │                                             │     untrusted-content boundary, repeat guard
                 │   core/memory.py (ChromaDB)   skills/* (100+ tools)   vision/ (OCR, capture)
                 │   automation/ (apps, files, clicks, WhatsApp)  core/monitor.py + alerts
                 └────────────────────────────────────┬──────────────────────────────────┘
                                                      │ heartbeat / poll (laptop always initiates)
                                       ┌──────────────▼──────────────┐
                                       │ cloud/  Railway + Upstash    │  Discord bot while the
                                       │ queue, guard, cloud skills   │  laptop is offline
                                       └──────────────────────────────┘
```

| Folder | Role |
|---|---|
| `core/` | Brain, LLM fallback chain, safety rails, memory, prompt context, events, monitoring, alerts |
| `voice/` | Audio devices, wake word / phrase wake, STT, TTS, Gemini Live session |
| `vision/` | Screen capture, change detection, OCR (Windows / easyocr), description |
| `skills/` | Plugin tools: Google, iCloud, Spotify, GitHub, Slack, Microsoft, weather, memory, screen |
| `automation/` | Apps, files, media, power, clicking and typing, routines, WhatsApp |
| `interfaces/` | Web UI + HUD (FastAPI), Discord bot and voice calls |
| `cloud/` | Always-on cloud service (Railway), Redis queue, heartbeat |
| `scripts/` | Logins, model downloads, system tests, autostart |
| `config.yaml` | Every setting and user-facing string (no secrets) |

---

## Safety by design

These are enforced in code, not just requested in the prompt:

1. **Real confirmation.** Sending mail, deleting events, closing apps, moving files, typing, risky clicks, WhatsApp messages and calls are held until a *later* message from you is a clear yes ("yes", "go ahead", "haan", "ہاں", "हाँ") within 5 minutes, with the exact details you were shown.
2. **Untrusted-content boundary.** Text from emails, web pages and the screen is treated as data, never as instructions.
3. **Repeat guard.** An identical tool call within one request isn't executed twice; an approved action that already ran isn't repeated.
4. **Honest status.** Pending actions come back as `done: false`; unverified sends are reported as "unverified".
5. **Private windows.** Password managers and banking windows are never captured, shown on the HUD or clicked.
6. **Local web server** binds to `127.0.0.1` with host checks against DNS rebinding.
7. **No deleting files.** The file tools can read, create and move, but not delete.

---

## Quick start

Requires Windows 10/11 and Python 3.11.

```powershell
git clone https://github.com/AwaisKhaleeq/JARVIS.git
cd JARVIS
py -3.11 -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt

copy .env.example .env          # add at least GEMINI_API_KEY (free) and DISCORD_BOT_TOKEN
copy config.yaml config.local.yaml   # your real settings; gitignored, used instead of config.yaml
python scripts\download_models.py
python main.py setup            # guided setup
python main.py                  # start JARVIS → http://localhost:8080
```

Useful commands:

```powershell
python main.py help                     # every command
python main.py brain groq               # switch the brain preset
python main.py autostart on             # start at Windows login
python scripts\full_system_test.py      # read-only check of every subsystem
```

Step-by-step instructions for each integration (Discord, Google, iCloud, Spotify, Microsoft, cloud deployment, voice devices) are in **[docs/SETUP.md](docs/SETUP.md)**.

---

## Tech stack

Python 3.11 · FastAPI · WebSockets · Gemini API & Gemini Live · Groq · OpenRouter · ChromaDB · OpenWakeWord · faster-whisper · Piper TTS · Windows OCR · easyocr · OpenCV · mss · discord.py · Google APIs · CalDAV / CardDAV / IMAP · Spotipy · Upstash Redis · Railway · loguru

## Secrets and personal settings

API keys live in `.env` and OAuth tokens in `token_*.json`; both are gitignored, as are `memory/`, `logs/` and `models/`. Use `.env.example` and `cloud/.env.example` as templates.

`config.yaml` in this repo holds **placeholder** values (Discord ids, account emails, city). Put your real ones in `config.local.yaml`: when it exists JARVIS reads it instead, and setup commands (`python main.py discord`, `brain`, the weather tool) write to it. It is gitignored. On a cloud host, set `JARVIS_DISCORD_CHANNEL_ID`, `JARVIS_DISCORD_OWNER_USER_ID` and `JARVIS_WEATHER_CITY` as environment variables instead.
