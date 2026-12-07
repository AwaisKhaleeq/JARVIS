"""
interfaces.web_ui — the local chat interface.

  routes.py   FastAPI routes: serves index.html/app.js, the /ws WebSocket for
              streaming chat + live status, and small REST endpoints
  index.html  dark sci-fi chat UI (markup + styles)
  app.js      WebSocket client, chat bubbles, status orb, push-to-talk, debug panel
"""
