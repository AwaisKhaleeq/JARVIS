"""
cloud/skills — makes the repo's shared skills (skills/) usable in the cloud.

Nothing is reimplemented: cloud_skills.py converts credentials that Railway
stores as environment variables into the token files the existing skill
modules expect, restricts JARVIS to skills that need no laptop, and adds a
cloud flavour of the Spotify play tools (prefer the phone/speaker).

Note: always import this as `cloud.skills` — the bare name `skills` is the
shared package at the repo root.
"""
