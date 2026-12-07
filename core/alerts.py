"""
core/alerts.py — how JARVIS reaches you on your phone when something is wrong.

Used by both the laptop (core/monitor.py: battery, disk, memory, broken
subsystems) and the always-on cloud (cloud/main.py: "the laptop stopped
responding"). Escalation by severity (config.yaml alerts.channels):

  warning   -> discord              DM to you on Discord (your phone gets a push notification)
  critical  -> discord + ntfy + phone_call
               ntfy        free high-priority push via the ntfy app (ntfy.sh), loud even on
                           "do not disturb" if you allow it in the app
               phone_call  a real phone call that speaks the problem (Twilio; optional, paid)

Every provider is optional: one that isn't configured is skipped silently, so
the minimum setup (Discord only) already works. The same problem (same `key`)
is not re-sent within alerts.cooldown_minutes. Nothing here ever raises.

Discord bots cannot ring a user like a call — that's why phone_call uses Twilio.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any, Callable
from xml.sax.saxutils import escape

from loguru import logger

from core.config import Config
from core.logger import log_action

SEVERITIES = ("info", "warning", "critical")


@dataclass
class Alert:
    """One problem to report."""

    key: str          # identifies the problem for de-duplication, e.g. "battery_critical"
    title: str        # short: "Battery critical"
    message: str      # full sentence, spoken on calls
    severity: str = "warning"


class AlertManager:
    """Sends alerts through Discord, ntfy and Twilio according to severity, with cooldowns."""

    def __init__(self, config: Config, discord_sender: Callable[[str], bool] | None = None,
                 call_sender: Callable[[str], bool] | None = None) -> None:
        """
        Parameters:
            discord_sender: function(text) -> bool that DMs the owner on Discord (blocking).
                            The laptop passes its notifier, the cloud passes its bot.
            call_sender:    function(spoken_text) -> bool that starts a Discord voice call
                            (channel "discord_call"; rings in the background).
        """
        self.config = config
        self.discord_sender = discord_sender
        self.call_sender = call_sender
        self._sent: dict[str, float] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------ providers
    def ntfy_configured(self) -> bool:
        """True if an ntfy topic is set."""
        return bool(self.config.secret("alerts.ntfy_topic_env"))

    def call_configured(self) -> bool:
        """True if every Twilio setting and your phone number are set."""
        return all(self.config.secret(f"alerts.{k}") for k in
                   ("twilio_account_sid_env", "twilio_auth_token_env", "twilio_from_number_env", "phone_number_env"))

    def _discord(self, alert: Alert) -> bool:
        """DM the owner on Discord."""
        if self.discord_sender is None:
            return False
        icon = {"critical": "🚨", "warning": "⚠️"}.get(alert.severity, "ℹ️")
        try:
            return bool(self.discord_sender(f"{icon} **{alert.title}** — {alert.message}"))
        except Exception as exc:
            logger.warning("Discord alert failed: {}", exc)
            return False

    def _ntfy(self, alert: Alert) -> bool:
        """Push via ntfy (https://ntfy.sh or a self-hosted server)."""
        import requests

        topic = self.config.secret("alerts.ntfy_topic_env")
        if not topic:
            return False
        priority = {"critical": "urgent", "warning": "high"}.get(alert.severity, "default")
        try:
            r = requests.post(f"{str(self.config.get('alerts.ntfy_server')).rstrip('/')}/{topic}",
                              data=alert.message.encode("utf-8"), timeout=15,
                              headers={"Title": f"{self.config.get('jarvis.name')}: {alert.title}".encode("utf-8"),
                                       "Priority": priority, "Tags": "rotating_light" if alert.severity == "critical"
                                       else "warning"})
            return r.status_code < 300
        except Exception as exc:
            logger.warning("ntfy alert failed: {}", exc)
            return False

    def _phone_call(self, alert: Alert) -> bool:
        """Ring your phone via Twilio and read the alert aloud (TwiML <Say>, no webhook needed)."""
        import requests

        if not self.call_configured():
            return False
        sid = self.config.secret("alerts.twilio_account_sid_env")
        token = self.config.secret("alerts.twilio_auth_token_env")
        name = str(self.config.get("jarvis.name"))
        user = str(self.config.get("jarvis.user_name", "Sir"))
        speech = escape(f"{user}, this is {name}. {alert.title}. {alert.message}")
        voice = escape(str(self.config.get("alerts.call_voice", "Polly.Brian")))
        loops = int(self.config.get("alerts.call_repeat", 2))
        twiml = f'<Response><Pause length="1"/><Say voice="{voice}" loop="{loops}">{speech}</Say></Response>'
        try:
            r = requests.post(f"{str(self.config.get('alerts.twilio_api_base')).rstrip('/')}/Accounts/{sid}/Calls.json",
                              auth=(sid, token), timeout=20,
                              data={"To": self.config.secret("alerts.phone_number_env"),
                                    "From": self.config.secret("alerts.twilio_from_number_env"), "Twiml": twiml})
            if r.status_code >= 300:
                logger.error("Twilio call failed: HTTP {} {}", r.status_code, r.text[:200])
                return False
            return True
        except Exception as exc:
            logger.warning("Phone call alert failed: {}", exc)
            return False

    def _discord_call(self, alert: Alert) -> bool:
        """Ring you on Discord and say the problem out loud (two-way: you can ask JARVIS about it)."""
        if self.call_sender is None:
            return False
        try:
            spoken = str(self.config.message("alert_call_script")).format(title=alert.title, message=alert.message)
            return bool(self.call_sender(spoken))
        except Exception as exc:
            logger.warning("Discord call alert failed: {}", exc)
            return False

    # --------------------------------------------------------------- send
    def send(self, alert: Alert, force: bool = False) -> dict[str, bool]:
        """
        Deliver an alert through the channels for its severity.

        Returns {channel: delivered}. Skips (returns {}) if the same alert key was
        sent within alerts.cooldown_minutes, unless force=True.
        """
        if not self.config.get("alerts.enabled", True):
            return {}
        severity = alert.severity if alert.severity in SEVERITIES else "warning"
        cooldown = float(self.config.get("alerts.cooldown_minutes", 30)) * 60
        now = time.time()
        with self._lock:
            if not force and now - self._sent.get(alert.key, 0) < cooldown:
                return {}
            self._sent[alert.key] = now
        channels = list((self.config.get("alerts.channels") or {}).get(severity) or [])
        senders = {"discord": self._discord, "ntfy": self._ntfy, "phone_call": self._phone_call,
                   "discord_call": self._discord_call}
        results = {ch: senders[ch](alert) for ch in channels if ch in senders}
        log_action("alert", f"{severity.upper()}: {alert.title}", **results)
        if channels and not any(results.values()):
            logger.error("Alert '{}' could not be delivered on any channel ({})", alert.title, ", ".join(channels))
        return results

    def clear(self, key: str) -> None:
        """Forget a problem's cooldown (it was resolved), so a recurrence alerts again."""
        with self._lock:
            self._sent.pop(key, None)

    def status(self) -> dict[str, Any]:
        """Which channels are usable."""
        return {"discord": self.discord_sender is not None, "ntfy": self.ntfy_configured(),
                "phone_call": self.call_configured(), "discord_call": self.call_sender is not None}


class CloudForwardingAlerts(AlertManager):
    """
    Laptop-side alerts when the cloud layer is configured: the alert goes to the cloud
    (POST /alert), which owns the Discord bot and the phone-call credentials. If the
    cloud can't be reached, falls back to sending ntfy / phone call directly from the laptop.
    """

    def __init__(self, config: Config, link: Any) -> None:
        """`link` is scripts.heartbeat_sender.CloudLink."""
        super().__init__(config, discord_sender=None)
        self.link = link

    def send(self, alert: Alert, force: bool = False) -> dict[str, bool]:
        """Forward to the cloud (it applies its own cooldown); fall back to direct delivery."""
        if not self.config.get("alerts.enabled", True):
            return {}
        if self.link.alert(alert.key, alert.title, alert.message, alert.severity):
            return {"cloud": True}
        logger.warning("Cloud unreachable — sending alert '{}' directly", alert.title)
        return super().send(alert, force)
