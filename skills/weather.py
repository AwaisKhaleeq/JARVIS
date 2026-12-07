"""
skills/weather.py — PHASE 6: current weather + short forecast via Open-Meteo.

Open-Meteo (open-meteo.com) is free and needs no API key, so this works on
both the laptop and the always-on cloud layer. The city comes from the tool
argument, or weather.city in config.yaml; it is geocoded with Open-Meteo's
geocoding API. Units: weather.units (metric | imperial).

Used by:
  * the brain, via the weather_get tool ("what's the weather in Lahore?")
  * the morning routine (automation/routines.py) for the spoken summary
"""

from __future__ import annotations

from typing import Any, Callable

from loguru import logger

from core.config import Config
from core.logger import log_action
from skills._common import ConfigHolder, ErrorState, FunctionSpec, build_tools, p, safe_api
from skills.base import Skill, Tool

CFG = ConfigHolder("weather")
ERRORS = ErrorState()
SERVICE = "Weather"

# WMO weather interpretation codes -> words (https://open-meteo.com/en/docs).
_WMO = {
    0: "clear sky", 1: "mainly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "freezing fog",
    51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 56: "freezing drizzle", 57: "freezing drizzle",
    61: "light rain", 63: "rain", 65: "heavy rain", 66: "freezing rain", 67: "freezing rain",
    71: "light snow", 73: "snow", 75: "heavy snow", 77: "snow grains", 80: "light showers", 81: "showers",
    82: "violent showers", 85: "snow showers", 86: "heavy snow showers", 95: "thunderstorm",
    96: "thunderstorm with hail", 99: "thunderstorm with heavy hail",
}


def _classify(exc: Exception) -> str | None:
    """Map network errors to a clear message."""
    import requests

    if isinstance(exc, (requests.ConnectionError, requests.Timeout)):
        return CFG.config.message("service_unreachable").format(service=SERVICE, error=exc)
    return None


@safe_api(SERVICE, ERRORS, _classify, default=lambda: None)
def get_weather(city: str | None = None) -> dict[str, Any] | None:
    """
    Current weather and today's high/low for a city.

    Parameters:
        city: city name, e.g. "Lahore" (default weather.city from config.yaml).

    Returns: {city, country, temperature, feels_like, humidity, wind, conditions,
    today_high, today_low, precipitation_chance, units} or None (reason recorded).
    """
    import requests

    name = str(city or CFG.get("city") or "").strip()
    if not name:
        ERRORS.record(CFG.config.message("weather_not_configured"))
        return None
    timeout = float(CFG.get("timeout_seconds", 10))
    geo = requests.get(str(CFG.require("geocoding_url")), params={"name": name, "count": 1}, timeout=timeout)
    geo.raise_for_status()
    places = geo.json().get("results") or []
    if not places:
        ERRORS.record(CFG.config.message("not_found").format(what="City", name=name, service=SERVICE))
        return None
    place = places[0]
    imperial = str(CFG.get("units", "metric")).lower() == "imperial"
    params = {
        "latitude": place["latitude"], "longitude": place["longitude"], "timezone": "auto", "forecast_days": 1,
        "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m",
        "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max",
    }
    if imperial:
        params.update(temperature_unit="fahrenheit", wind_speed_unit="mph")
    forecast = requests.get(str(CFG.require("forecast_url")), params=params, timeout=timeout)
    forecast.raise_for_status()
    data = forecast.json()
    current, daily = data.get("current") or {}, data.get("daily") or {}

    def first(key: str) -> Any:
        """First value of a daily series (None if missing)."""
        values = daily.get(key) or []
        return values[0] if values else None

    return {
        "city": place.get("name"), "country": place.get("country"),
        "latitude": place.get("latitude"), "longitude": place.get("longitude"),
        "temperature": current.get("temperature_2m"), "feels_like": current.get("apparent_temperature"),
        "humidity": current.get("relative_humidity_2m"), "wind": current.get("wind_speed_10m"),
        # weather_code 0 means "clear sky", so test for None rather than truthiness.
        "conditions": _WMO.get(int(current["weather_code"]), "unknown")
        if current.get("weather_code") is not None else "unknown",
        "today_high": first("temperature_2m_max"), "today_low": first("temperature_2m_min"),
        "precipitation_chance": first("precipitation_probability_max"),
        "units": "°F, mph" if imperial else "°C, km/h",
    }


def summary(city: str | None = None) -> str | None:
    """One spoken-style sentence about the weather, or None if unavailable (used by routines)."""
    w = get_weather(city)
    if not w:
        return None
    unit = "°F" if "F" in w["units"] else "°C"
    rain = f", {w['precipitation_chance']}% chance of rain" if w.get("precipitation_chance") is not None else ""
    return (f"In {w['city']} it's {round(w['temperature'])}{unit} and {w['conditions']}, "
            f"high of {round(w['today_high'])}, low of {round(w['today_low'])}{rain}.")


@safe_api(SERVICE, ERRORS, _classify, default=lambda: None)
def set_default_city(city: str) -> dict[str, Any] | None:
    """
    Make `city` the default for weather questions and the morning routine. Checked first (it must
    be a real place), then saved to config.yaml (weather.city), so it survives restarts.
    """
    name = str(city or "").strip()
    found = get_weather(name) if name else None
    if not found:
        return None  # not a place Open-Meteo knows (reason recorded by get_weather)
    from core.cli import _set_config_value

    saved = _set_config_value("weather.city", found["city"])
    CFG.config.set("weather.city", found["city"])  # takes effect now, without a restart
    log_action("weather", "Default city set", city=found["city"], saved=saved)
    return {"default_city": found["city"], "saved_to_config": saved}


SKILL_SPECS: list[FunctionSpec] = [
    FunctionSpec("weather_set_default_city", set_default_city,
                 "Set the user's default city for weather (and the morning routine); saved permanently.",
                 {"city": p("string", "City name")}, ("city",), writes=True),
    FunctionSpec("weather_get", get_weather,
                 "Current weather and today's forecast for a city. Use for 'what's the weather', 'will it rain'.",
                 {"city": p("string", "City name; omit to use the user's configured city")}),
]
#: {tool_name: function}
SKILLS: dict[str, Callable[..., Any]] = {s.name: s.func for s in SKILL_SPECS}


class WeatherSkill(Skill):
    """Weather via Open-Meteo (no key needed)."""

    name = "weather"
    description = "Current weather and forecast (Open-Meteo, no API key)"
    phase = 6

    def __init__(self, config: Config) -> None:
        """Configure the weather module."""
        super().__init__(config)
        CFG.configure(config)

    async def setup(self) -> None:
        """Nothing to connect — just note whether a default city is set."""
        if not CFG.get("city"):
            logger.info("Weather: no default city (weather.city) — the user must name one")

    def tools(self) -> list[Tool]:
        """The weather tool."""
        return build_tools(SKILL_SPECS, ERRORS, "weather")

    def prompt_guide(self) -> str | None:
        """One-line description for the system prompt."""
        return "Weather tool (weather_get): live weather and today's forecast for any city."


__all__ = ["SKILLS", "SKILL_SPECS", "WeatherSkill", "get_weather", "summary"]
