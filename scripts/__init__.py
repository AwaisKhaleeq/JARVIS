"""
scripts — command-line tools for JARVIS.

Most files here are standalone (`python scripts/<name>.py`). A few are ALSO
imported by main.py (Phase 6A) to run inside the JARVIS process:
  heartbeat_sender.py  CloudLink / HeartbeatSender / CloudNotifier (laptop <-> cloud)
  queue_drain.py       TaskExecutor / drain_queue (runs queued tasks on startup)
This file only makes `from scripts.heartbeat_sender import ...` work.
"""
