"""
cloud — PHASE 6A: the always-on JARVIS layer (deployed to Railway).

Runs 24/7 so JARVIS is reachable on Discord even when the laptop is off.

  main.py       FastAPI app + uvicorn entry point (`python cloud/main.py`)
  bot.py        the ONE Discord bot (authoritative — the laptop never runs its own
                Discord listener while the cloud is configured)
  brain.py      Groq brain with only the skills that work without the laptop
  router.py     per message: answer in the cloud, forward to the online laptop, or queue it
  queue.py      task queue in Upstash Redis (HTTP — no persistent connection)
  heartbeat.py  POST /heartbeat from the laptop, GET /laptop-status
  skills/cloud_skills.py  credentials from env vars -> files, cloud-safe skill set

Laptop <-> cloud (the cloud can never reach the laptop directly — it sits
behind NAT and listens on localhost only — so the LAPTOP always initiates):
  laptop --POST /heartbeat (60 s)----------------> cloud   "I'm online"
  laptop --GET  /tasks/pull (5 s)----------------> cloud   "anything for me?"
  laptop --POST /tasks/result--------------------> cloud -> Discord reply
  laptop --POST /notify, /ask--------------------> cloud -> Discord
All laptop-facing endpoints require the shared CLOUD_SECRET header.

Shared code: the cloud imports the repo's skills/, core/config.py,
core/logger.py, core/brain.py (with a memory that skips ChromaDB) and
interfaces/discord/bot.py — nothing laptop-only (voice, vision, automation).
"""
