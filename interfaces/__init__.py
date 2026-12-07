"""
interfaces — the ways you talk to JARVIS.

  web_ui/   local dark-theme chat UI served by FastAPI (WebSocket streaming)
  discord/  discord.py bot for two-way chat and proactive notifications

Both run inside the same process as the FastAPI server (as routes and as a
background asyncio task) and both send every message to core.brain.Brain.
"""
