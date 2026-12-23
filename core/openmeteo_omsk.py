"""
Получение текущей погоды через бесплатное API Open-Meteo (без ключа и токена).

По умолчанию — Омск. Можно передать другой город (через геокодер Open-Meteo)
или явные координаты.

Зависимости:
    pip install requests

Документация API: https://open-meteo.com/en/docs
"""

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Optional, Tuple

import requests

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"

# Координаты Омска (по умолчанию)
OMSK_LAT, OMSK_LON = 54.9914, 73.3645

# Расшифровка WMO weather code (https://open-meteo.com/en/docs)
WMO_CODES = {
    0: "ясно",
    1: "преимущественно ясно",
    2: "переменная облачность",
    3: "пасмурно",
    45: "туман",
    48: "изморозь",
    51: "морось слабая",
    53: "морось умеренная",
    55: "морось сильная",
    56: "ледяная морось слабая",
    57: "ледяная морось сильная",
    61: "дождь слабый",
    63: "дождь умеренный",
    65: "дождь сильный",
    66: "ледяной дождь слабый",
    67: "ледяной дождь сильный",
    71: "снег слабый",
    73: "снег умеренный",
    75: "снег сильный",
    77: "снежная крупа",
    80: "ливень слабый",
    81: "ливень умеренный",
    82: "ливень сильный",
    85: "снегопад слабый",
    86: "снегопад сильный",
    95: "гроза",
    96: "гроза со слабым градом",
    99: "гроза с сильным градом",
}

# Направление ветра по градусам (16 румбов)
_WIND_DIRS = [
    "С", "ССВ", "СВ", "ВСВ", "В", "ВЮВ", "ЮВ", "ЮЮВ",
    "Ю", "ЮЮЗ", "ЮЗ", "ЗЮЗ", "З", "ЗСЗ", "СЗ", "ССЗ",
]


@dataclass
class Weather:
    city: str
    lat: Optional[float] = None
    lon: Optional[float] = None
    country: Optional[str] = None
    temperature: Optional[float] = None        # °C
    feels_like: Optional[float] = None         # °C
    condition: Optional[str] = None            # текстовое описание
    humidity: Optional[int] = None             # %
    wind_speed: Optional[float] = None         # км/ч
    wind_dir: Optional[str] = None             # румб (С, ЮЗ, ...)
    pressure_mmhg: Optional[float] = None      # мм рт. ст.
    time: Optional[str] = None                 # локальное время замера

    def __str__(self) -> str:
        wind_speed_ms = self.wind_speed / 3.6
        lines = [f"{self.city} ({self.country if self.country else "UNK"}) {self.temperature:+.0f}({self.feels_like:+.0f}),{self.condition},{self.wind_dir},{wind_speed_ms:.1f}м/с,{self.humidity}%,{self.pressure_mmhg:.0f}мм.р.с."]
        return "\n".join(lines)

    def __str2__(self) -> str:
        lines = [f"{"Погода в г. " if self.lat and self.lon else ""}{self.city} ({self.country if self.country else "UNKNOWN"})"]
        if self.lat and self.lon:
            lines.append(f"  Координаты: {self.lat}, {self.lon}")
        if self.time:
            lines.append(f"  Время:          {self.time}")
        if self.temperature is not None:
            lines.append(f"  Температура:    {self.temperature:+.0f} °C")
        if self.feels_like is not None:
            lines.append(f"  Ощущается как:  {self.feels_like:+.0f} °C")
        if self.condition:
            lines.append(f"  Состояние:      {self.condition}")
        if self.wind_speed is not None:
            wind = f"{self.wind_speed:.0f} км/ч"
            if self.wind_dir:
                wind += f", {self.wind_dir}"
            lines.append(f"  Ветер:          {wind}")
        if self.humidity is not None:
            lines.append(f"  Влажность:      {self.humidity} %")
        if self.pressure_mmhg is not None:
            lines.append(f"  Давление:       {self.pressure_mmhg:.0f} мм рт. ст.")
        return "\n".join(lines)


def _deg_to_compass(deg: Optional[float]) -> Optional[str]:
    if deg is None:
        return None
    idx = int((deg / 22.5) + 0.5) % 16
    return _WIND_DIRS[idx]


def _proxies(proxy: Optional[str]) -> Optional[dict]:
    """requests-словарь прокси или None (тогда requests сам читает HTTPS_PROXY из окружения)."""
    return {"http": proxy, "https": proxy} if proxy else None


logger = logging.getLogger(__name__)

# Попытки запроса: сначала напрямую, затем (если задан прокси) через него.
DIRECT_ATTEMPTS = 2
PROXY_ATTEMPTS = 2
DIRECT_TIMEOUT = 5      # прямой путь у части провайдеров глохнет — не ждём долго
RETRY_PAUSE = 1.0


def _get_with_fallback(url: str, params: dict, timeout: int, proxy: Optional[str]) -> requests.Response:
    """
    GET с повторами: DIRECT_ATTEMPTS раз напрямую, затем PROXY_ATTEMPTS раз через proxy
    (нет прокси — только прямые). Повтор при сетевой ошибке, таймауте и ответе 5xx;
    остальные коды (4xx) возвращаются сразу. После последней неудачи — исключение
    requests или ответ 5xx (его поднимет raise_for_status у вызывающего).
    Синхронная: вызывать через asyncio.to_thread.
    """
    routes = [None] * DIRECT_ATTEMPTS + ([proxy] * PROXY_ATTEMPTS if proxy else [])
    for i, route in enumerate(routes):
        via = "прямой" if route is None else "прокси"
        last = i == len(routes) - 1
        t = min(timeout, DIRECT_TIMEOUT) if route is None else timeout
        try:
            resp = requests.get(url, params=params, timeout=t, proxies=_proxies(route))
        except requests.RequestException as e:
            if last:
                raise
            logger.warning(f"   🌤 Open-Meteo, попытка {i + 1}/{len(routes)} ({via}): {e}")
        else:
            if resp.status_code < 500 or last:
                return resp
            logger.warning(f"   🌤 Open-Meteo, попытка {i + 1}/{len(routes)} ({via}): код {resp.status_code}")
        time.sleep(RETRY_PAUSE)


def geocode_city(name: str, timeout: int = 15, proxy: Optional[str] = None) -> Tuple[float, float, str, str]:
    """Находит координаты города по названию через геокодер Open-Meteo."""
    resp = _get_with_fallback(
        GEOCODING_URL,
        {"name": name, "count": 1, "language": "ru", "format": "json"},
        timeout,
        proxy,
    )
    resp.raise_for_status()
    results = resp.json().get("results")
    if not results:
        return None, None, f"Город не найден: {name!r}", None
    r = results[0]
    return r["latitude"], r["longitude"], r["name"], r["country"]


async def get_weather(
    city: str = "Омск",
    lat: Optional[float] = None,
    lon: Optional[float] = None,
    timeout: int = 15,
    proxy: Optional[str] = None,
) -> Weather:
    """
    Возвращает текущую погоду.

    - Если переданы lat и lon — используются они (city идёт как подпись).
    - Иначе для 'Омск' берутся встроенные координаты, для остальных
      городов координаты ищутся через геокодер.
    - proxy — URL HTTP(S)-прокси для запросов к Open-Meteo (api.open-meteo.com
      у части провайдеров недоступен); None — напрямую.
    """
    if lat is None or lon is None:
        if city.strip().lower() in ("омск", "omsk"):
            lat, lon, city_name, country = OMSK_LAT, OMSK_LON, "Омск", "Россия"
        else:
            # requests синхронный — в потоке, чтобы сбой сети не вешал цикл событий бота
            lat, lon, city_name, country = await asyncio.to_thread(geocode_city, city, timeout, proxy)
    else:
        city_name = city


    if not lat and not lon and not country:
        return Weather(
            city=city_name,
            country=country
        )


    params = {
        "latitude": lat,
        "longitude": lon,
        "current": ",".join([
            "temperature_2m",
            "relative_humidity_2m",
            "apparent_temperature",
            "weather_code",
            "surface_pressure",
            "wind_speed_10m",
            "wind_direction_10m",
        ]),
        "wind_speed_unit": "kmh",
        "timezone": "auto",
    }

    resp = await asyncio.to_thread(_get_with_fallback, FORECAST_URL, params, timeout, proxy)
    resp.raise_for_status()
    cur = resp.json().get("current", {})

    pressure_hpa = cur.get("surface_pressure")
    pressure_mmhg = pressure_hpa * 0.750062 if pressure_hpa is not None else None

    return Weather(
        city=city_name,
        lat=lat,
        lon=lon,
        country=country,
        temperature=cur.get("temperature_2m"),
        feels_like=cur.get("apparent_temperature"),
        condition=WMO_CODES.get(cur.get("weather_code"), "н/д"),
        humidity=cur.get("relative_humidity_2m"),
        wind_speed=cur.get("wind_speed_10m"),
        wind_dir=_deg_to_compass(cur.get("wind_direction_10m")),
        pressure_mmhg=pressure_mmhg,
        time=cur.get("time"),
    )

if __name__ == "__main__":
    try:
        print(get_weather("Омск"))
        # Пример для другого города:
        # print(get_weather("Новосибирск"))
    except requests.RequestException as e:
        print(f"Ошибка сети: {e}")
    except Exception as e:
        print(f"Ошибка: {e}")
