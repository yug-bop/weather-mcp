"""A small local MCP server with one tool: get_weather.

Data comes from Open-Meteo (https://open-meteo.com). If its forecast is unavailable,
the server falls back to MET Norway (https://api.met.no). No API key is needed.

It runs in two ways:
  uv run server.py          on your own computer, for Claude Desktop (stdio)
  uv run server.py --http   online, at an address ending in /mcp

On your own computer it talks to Claude over stdin/stdout, so nothing here may
use print(): any stray text on stdout would corrupt the conversation. Logs go to
stderr.
"""

import asyncio
import logging
import os
import sys
import time
import unicodedata
from collections import deque
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
TIMEOUT_SECONDS = 15

# Open-Meteo's free service allows 600 calls a minute, 5,000 an hour and 10,000 a
# day. Everyone using this server shares that allowance, so stop a little short.
# Each entry is (seconds, calls allowed). Restarting the server resets the count.
CALL_LIMITS = [(60, 500), (3600, 4500), (86400, 9000)]

# The backup. Its terms (https://api.met.no/doc/TermsOfService) require a contact in
# the User-Agent, fewer than 20 calls a second, and no repeat of the same request for
# 3 hours (30 minutes in the Nordic region) or before the reply's Expires time.
MET_URL = "https://api.met.no/weatherapi/locationforecast/2.0/complete"
MET_HEADERS = {"User-Agent": "CityWeather/1.1 github.com/yug-bop/weather-mcp"}
MET_REUSE_SECONDS = 3 * 3600
MET_CALL_GAP_SECONDS = 0.1
MET_HOURS_KEPT = 24
MET_PLACES_KEPT = 500

# Common short names that differ from the official two-letter country code.
COUNTRY_ALIASES = {
    "uk": "GB",
    "great britain": "GB",
    "england": "GB",
    "scotland": "GB",
    "wales": "GB",
    "northern ireland": "GB",
    "usa": "US",
    "u.s.": "US",
    "u.s.a.": "US",
    "united states of america": "US",
    "america": "US",
    "uae": "AE",
}

# Log problems only. The more detailed level would record the cities people ask for.
mcp = MCPServer("City Weather", version="1.1.0", log_level="WARNING")
recent_calls: deque[float] = deque()


class MetForecast(BaseModel):
    """A MET Norway reply kept in memory so the same request isn't repeated."""

    hours: list[dict[str, Any]]
    last_modified: str | None
    reuse_until: float


met_forecasts: dict[tuple[float, float], MetForecast] = {}
met_lock = asyncio.Lock()  # One call at a time.
met_paused_until = 0.0


class Weather(BaseModel):
    """Current conditions. A null value means the service did not supply it."""

    city: str = Field(description="The city that was matched")
    region: str | None = Field(description="State or region of the matched city")
    country: str | None = Field(description="Country of the matched city")
    temperature_c: float | None = Field(description="Air temperature in °C")
    feels_like_c: float | None = Field(description="Feels-like temperature in °C")
    humidity_percent: float | None = Field(description="Relative humidity in %")
    rain_mm: float | None = Field(
        description="Steady rain in mm over the interval ending at reading_time"
    )
    showers_mm: float | None = Field(
        description="Rain from showers in mm over the same interval, counted separately from rain_mm"
    )
    precipitation_next_hour_mm: float | None = Field(
        default=None,
        description="Rain, showers and snow together, in mm, expected in the hour starting at "
        "reading_time. Only the backup source supplies it, in place of rain_mm and showers_mm",
    )
    wind_speed_kmh: float | None = Field(description="Wind speed in km/h at 10 m")
    wind_direction_degrees: float | None = Field(
        description="Direction the wind blows from, in degrees (0 = north, 90 = east)"
    )
    reading_time: str = Field(description="Time the values are for, with UTC offset")
    timezone: str | None = Field(description="Time zone of the city")
    interval_minutes: float | None = Field(
        description="Length of the interval that the rain amounts cover"
    )
    source: str = Field(
        default="Weather data by Open-Meteo.com (CC BY 4.0)",
        description="Where the data came from, and the credit its licence requires. "
        "Tell the user when this says the backup was used",
    )


def check_call_limit() -> None:
    """Count one call to Open-Meteo, or raise if the shared allowance is used up."""
    now = time.monotonic()
    while recent_calls and now - recent_calls[0] >= CALL_LIMITS[-1][0]:
        recent_calls.popleft()
    for seconds, allowed in CALL_LIMITS:
        if len(recent_calls) >= allowed and now - recent_calls[-allowed] < seconds:
            raise ToolError(
                "This weather server has reached its usage limit. Please try again later. "
                "No weather data is available."
            )
    recent_calls.append(now)


async def fetch_json(url: str, params: dict[str, Any], service: str) -> dict[str, Any]:
    """Call Open-Meteo, turning any failure into a clear message."""
    check_call_limit()
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
            response = await client.get(url, params=params)
            response.raise_for_status()
            data = response.json()
    except httpx.TimeoutException as exc:
        raise ToolError(
            f"The Open-Meteo {service} service did not reply within "
            f"{TIMEOUT_SECONDS} seconds. No weather data is available."
        ) from exc
    except httpx.HTTPStatusError as exc:
        raise ToolError(
            f"The Open-Meteo {service} service returned an error "
            f"(HTTP {exc.response.status_code}). No weather data is available."
        ) from exc
    except httpx.HTTPError as exc:
        raise ToolError(
            f"Could not reach the Open-Meteo {service} service. "
            "Check the internet connection. No weather data is available."
        ) from exc
    except ValueError as exc:
        raise ToolError(
            f"The Open-Meteo {service} service sent a reply that could not be read. "
            "No weather data is available."
        ) from exc
    if not isinstance(data, dict):
        raise ToolError(
            f"The Open-Meteo {service} service sent an unexpected reply. "
            "No weather data is available."
        )
    return data


def simplify(name: str) -> str:
    """Lower-case a name and remove accents, so 'São' and 'sao' compare equal."""
    decomposed = unicodedata.normalize("NFKD", name)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


def is_partial_match(query: str, name: str) -> bool:
    """True if the query is only the start of a longer word, e.g. India -> Indianapolis.

    'Frankfurt' -> 'Frankfurt am Main' is fine, and so is 'Bombay' -> 'Mumbai'.
    """
    rest = simplify(name).removeprefix(simplify(query))
    return rest != simplify(name) and rest[:1].isalpha()


async def find_city(city: str, country: str | None) -> dict[str, Any]:
    """Return the best match for the city, or raise if there is none."""
    params: dict[str, Any] = {"name": city, "count": 100, "language": "en", "format": "json"}

    country_code = None
    if country:
        country_code = COUNTRY_ALIASES.get(country.casefold())
        if country_code is None and len(country) == 2 and country.isalpha():
            country_code = country.upper()
        if country_code:
            params["countryCode"] = country_code

    data = await fetch_json(GEOCODING_URL, params, "city search")
    # Feature codes starting with PPL are populated places. This skips airports,
    # rivers, whole countries and so on that happen to share the name.
    places = [
        p for p in data.get("results") or [] if str(p.get("feature_code", "")).startswith("PPL")
    ]
    if not places:
        where = f" in '{country}'" if country else ""
        raise ToolError(
            f"City not found: no match for '{city}'{where}. "
            "Check the spelling. No weather data is available."
        )

    exact = [p for p in places if not is_partial_match(city, str(p.get("name", "")))]
    if not exact:
        similar = list(dict.fromkeys(f"{p.get('name')} ({p.get('country')})" for p in places))
        raise ToolError(
            f"City not found: no match for '{city}'. "
            f"Similar names: {', '.join(similar[:5])}. No weather data is available."
        )
    places = exact

    if country and not country_code:
        matches = [p for p in places if str(p.get("country", "")).casefold() == country.casefold()]
        if not matches:
            found = sorted({p["country"] for p in places if p.get("country")})
            raise ToolError(
                f"City not found: no match for '{city}' in '{country}'. "
                f"Places with a similar name were found in: {', '.join(found[:10])}. "
                "Check the country spelling, or use its two-letter code."
            )
        places = matches

    return places[0]  # Open-Meteo lists the most relevant match first.


async def fetch_met_hours(latitude: float, longitude: float) -> list[dict[str, Any]]:
    """Return MET Norway's hourly forecast, from memory if it was fetched recently."""
    global met_paused_until
    key = (round(latitude, 4), round(longitude, 4))  # More decimals are not allowed.
    async with met_lock:
        saved = met_forecasts.get(key)
        if saved and time.time() < saved.reuse_until:
            return saved.hours
        if time.time() < met_paused_until:
            raise ToolError("The backup service, MET Norway, is unavailable.")

        headers = dict(MET_HEADERS)
        if saved and saved.last_modified:
            headers["If-Modified-Since"] = saved.last_modified
        await asyncio.sleep(MET_CALL_GAP_SECONDS)
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS, follow_redirects=True) as client:
                response = await client.get(
                    MET_URL, params={"lat": key[0], "lon": key[1]}, headers=headers
                )
            if response.status_code == 304 and saved:
                hours = saved.hours
            else:
                response.raise_for_status()
                hours = response.json()["properties"]["timeseries"][:MET_HOURS_KEPT]
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            # Back off, and for longer if MET Norway is refusing our calls.
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            met_paused_until = time.time() + (600 if status in (403, 429) else 60)
            detail = f" (HTTP {status})" if status else ""
            raise ToolError(f"The backup service, MET Norway, also failed{detail}.") from exc

        if response.status_code == 203:
            logging.getLogger(__name__).warning("MET Norway is retiring this forecast version.")

        reuse_until = time.time() + MET_REUSE_SECONDS
        try:
            expires = parsedate_to_datetime(response.headers["Expires"]).timestamp()
            reuse_until = max(reuse_until, expires)
        except (KeyError, ValueError):
            pass
        met_forecasts.pop(key, None)
        while len(met_forecasts) >= MET_PLACES_KEPT:
            del met_forecasts[next(iter(met_forecasts))]  # Oldest first.
        met_forecasts[key] = MetForecast(
            hours=hours,
            last_modified=response.headers.get("Last-Modified"),
            reuse_until=reuse_until,
        )
        return hours


async def get_backup_weather(place: dict[str, Any], city: str) -> Weather:
    """Return MET Norway's forecast for the current hour, or raise if there is none."""
    hours = await fetch_met_hours(place["latitude"], place["longitude"])
    now = datetime.now(timezone.utc)
    try:
        started = [h for h in hours if datetime.fromisoformat(h["time"]) <= now]
        hour = started[-1]
        start = datetime.fromisoformat(hour["time"])
        values = hour["data"]["instant"]["details"]
        temperature = values["air_temperature"]
        next_hour = hour["data"].get("next_1_hours", {}).get("details", {})
    except (IndexError, KeyError, TypeError, ValueError) as exc:
        raise ToolError("The backup service, MET Norway, sent no current values.") from exc
    if now - start > timedelta(hours=1):
        raise ToolError("The backup service, MET Norway, sent no current values.")

    zone_name = place.get("timezone")
    try:
        local_start = start.astimezone(ZoneInfo(zone_name))
    except (ZoneInfoNotFoundError, TypeError, ValueError):
        zone_name, local_start = "UTC", start

    wind = values.get("wind_speed")
    return Weather(
        city=place.get("name", city),
        region=place.get("admin1"),
        country=place.get("country"),
        temperature_c=temperature,
        feels_like_c=values.get("apparent_air_temperature"),
        humidity_percent=values.get("relative_humidity"),
        rain_mm=None,
        showers_mm=None,
        precipitation_next_hour_mm=next_hour.get("precipitation_amount"),
        wind_speed_kmh=round(wind * 3.6, 1) if wind is not None else None,  # From m/s.
        wind_direction_degrees=values.get("wind_from_direction"),
        reading_time=local_start.isoformat(),
        timezone=zone_name,
        interval_minutes=None,
        source="Backup used because Open-Meteo was unavailable: forecast for the current hour, "
        "based on data from MET Norway (https://api.met.no), with wind speed converted to km/h. "
        "Licence: CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/). "
        "City search by Open-Meteo.com",
    )


@mcp.tool()
async def get_weather(city: str, country: str | None = None) -> Weather:
    """Get the current weather for a city.

    Always tell the user which city and country were matched, since many places
    share a name. If this tool returns an error, report it; do not guess values.

    Args:
        city: City name only, for example "Mumbai".
        country: Optional country name or two-letter code, for example "India" or "IN".
    """
    city = city.strip()
    country = (country or "").strip() or None
    if not city:
        raise ToolError("Please give a city name.")

    place = await find_city(city, country)
    if place.get("latitude") is None or place.get("longitude") is None:
        raise ToolError(f"Open-Meteo has no coordinates for '{city}'. No weather data is available.")

    try:
        data = await fetch_json(
            FORECAST_URL,
            {
                "latitude": place["latitude"],
                "longitude": place["longitude"],
                "current": "temperature_2m,apparent_temperature,relative_humidity_2m,"
                "rain,showers,wind_speed_10m,wind_direction_10m",
                "temperature_unit": "celsius",
                "wind_speed_unit": "kmh",
                "precipitation_unit": "mm",
                "timezone": "auto",
            },
            "forecast",
        )
    except ToolError as exc:
        try:
            return await get_backup_weather(place, city)
        except ToolError as backup_exc:
            raise ToolError(f"{exc} {backup_exc}") from backup_exc

    current = data.get("current") or {}
    if current.get("temperature_2m") is None or not current.get("time"):
        raise ToolError(
            f"Open-Meteo found {place.get('name', city)} but sent no current reading for it. "
            "No weather data is available."
        )

    reading_time = current["time"]
    offset = data.get("utc_offset_seconds")
    if offset is not None:
        local_zone = timezone(timedelta(seconds=offset))
        reading_time = datetime.fromisoformat(reading_time).replace(tzinfo=local_zone).isoformat()

    interval = current.get("interval")
    return Weather(
        city=place.get("name", city),
        region=place.get("admin1"),
        country=place.get("country"),
        temperature_c=current["temperature_2m"],
        feels_like_c=current.get("apparent_temperature"),
        humidity_percent=current.get("relative_humidity_2m"),
        rain_mm=current.get("rain"),
        showers_mm=current.get("showers"),
        wind_speed_kmh=current.get("wind_speed_10m"),
        wind_direction_degrees=current.get("wind_direction_10m"),
        reading_time=reading_time,
        timezone=data.get("timezone"),
        interval_minutes=interval / 60 if interval is not None else None,
    )


@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request) -> Response:
    """Lets the hosting company check that the server is up."""
    return JSONResponse({"status": "ok"})


@mcp.custom_route("/mcp/.well-known/glama.json", methods=["GET"])
async def glama_claim(request: Request) -> Response:
    """Proves to the Glama directory who owns this server. Public by design.

    Keep this in place: Glama needs it to stay published for the listing to stay verified.
    """
    return JSONResponse(
        {
            "$schema": "https://glama.ai/mcp/schemas/connector.json",
            "claim": "glama_claim_4pHSQdFAgkBKbENex8WHNOLeE6LfXlMH",
        }
    )


if __name__ == "__main__":
    if "--http" in sys.argv[1:]:
        # The hosting company chooses the port and passes it in as PORT.
        # Each request stands alone, so a restart does not break anyone's chat.
        mcp.run(
            transport="streamable-http",
            host="0.0.0.0",
            port=int(os.environ.get("PORT", "8000")),
            stateless_http=True,
            json_response=True,
        )
    else:
        mcp.run(transport="stdio")
