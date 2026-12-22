"""Погода на матче — Open-Meteo (без ключа, некоммерческое использование, CC BY 4.0: подпись — на экране матча)."""
import time

from ..model import ts
from .base import HttpxSource

GEO = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST = "https://api.open-meteo.com/v1/forecast"
AHEAD = 5 * 86400       # прогноз дальше пяти дней не показываем — он ещё гуляет
BEHIND = 60 * 86400     # архив прогнозов отдают примерно за три месяца
FIELDS = ("temperature_2m", "relative_humidity_2m", "cloud_cover", "precipitation", "weather_code")

# коды WMO → ключи описаний, которые уже знает фронт
_WMO = {0: "clear", 1: "clear", 2: "partly_cloudy", 3: "cloudy", 45: "foggy", 48: "foggy",
        51: "light_rain", 53: "light_rain", 55: "rain", 56: "light_rain", 57: "rain",
        61: "light_rain", 63: "rain", 65: "heavy_rain", 66: "light_rain", 67: "heavy_rain",
        71: "snowy", 73: "snowy", 75: "snowy", 77: "snowy", 80: "light_rain", 81: "rain", 82: "heavy_rain",
        85: "snowy", 86: "snowy", 95: "thunderstorms", 96: "thunderstorms", 99: "thunderstorms"}


# как город зовут в справочнике Open-Meteo, если ESPN пишет иначе
CITY = {"La Coruña": "A Coruña"}


class OpenMeteo(HttpxSource):
    name = "openmeteo"
    timeout = 6

    async def place(self, city: str) -> dict:
        return await self.get(GEO, {"name": CITY.get(city, city), "count": 10, "language": "en", "format": "json"}, kind="geo")

    async def hourly(self, lat: float, lon: float, day: str) -> dict:
        return await self.get(FORECAST, {"latitude": lat, "longitude": lon, "hourly": ",".join(FIELDS),
                                         "start_date": day, "end_date": day, "timezone": "UTC"}, kind="hourly")


def due(kickoff: str | None, now: float | None = None) -> bool:
    ko, now = ts(kickoff), time.time() if now is None else now
    return ko is not None and now - BEHIND <= ko <= now + AHEAD


def pick_place(raw: dict, country: str | None = None) -> tuple[float, float] | None:
    """Самый крупный город с этим именем; страна известна — только в ней: тёзка за океаном хуже, чем без погоды."""
    rows = [r for r in raw.get("results") or [] if r.get("latitude") is not None]
    if country:
        c = country.strip().lower()
        rows = [r for r in rows if c in (str(r.get("country") or "").lower(), str(r.get("country_code") or "").lower())]
    if not rows:
        return None
    r = max(rows, key=lambda r: r.get("population") or 0)
    return r["latitude"], r["longitude"]


def normalize(raw: dict, kickoff: str) -> dict | None:
    """Час, в который начинается матч."""
    h = raw.get("hourly") or {}
    try:
        i = (h.get("time") or []).index(f"{kickoff[:13]}:00")
    except ValueError:
        return None

    def v(k):
        a = h.get(k) or []
        return a[i] if i < len(a) else None

    if v("temperature_2m") is None:
        return None
    word = _WMO.get(v("weather_code"))
    return {"temp": round(v("temperature_2m")), "key": f"weather_condition_{word}" if word else None, "text": None,
            "humidity": v("relative_humidity_2m"), "cloud": v("cloud_cover"), "precip": v("precipitation"),
            "icon": None, "at": f"{kickoff[:13]}:00:00Z", "source": "openmeteo"}
