from __future__ import annotations

import logging
import random
import re
from dataclasses import dataclass
from typing import Any, Callable, Coroutine

import requests

from .agentver import get_agent_version
from .botver import BOT_VERSION, deployed_at
from .currency import convert as convert_currency, get_rates
from .doomsday import get_doomsday
from .fuel import get_fuel
from .mercury import get_mercury
from .moon import OMSK_LAT, OMSK_LON, get_moon
from .sun import get_sun
from .traffic import get_traffic_omsk
from .uvb76 import get_uvb76
from .versions import get_latest_versions
from .weather import from_lat, get_daily_forecast, get_weather, to_lat
from .openmeteo_omsk import get_weather as openmeteo_get_weather

logger = logging.getLogger(__name__)


@dataclass
class Context:
    text: str
    args: str           # текст после имени команды
    hops: int
    route_data: dict | None
    weather_api_key: str
    config: dict
    mc: Any
    sender_key: str = ""
    sender_name: str = ""


async def _ping(ctx: Context) -> str | None:
    if ctx.hops == 0:
        route_info = "Direct 📡"
    elif ctx.route_data and ctx.route_data.get('path_len'):
        path = ctx.route_data.get('path', '')
        path_len = ctx.route_data.get('path_len', ctx.hops)

        step = len(path) // path_len;

        addrs = [path[i:i+step] for i in range(0, len(path), step)]
        route_info = f"{path_len}🐇: {'>'.join(addrs)}"
        logger.info(f"   🔍 /ping: route={ctx.route_data}, info={route_info}")
    else:
        route_info = f"{ctx.hops}🐇"
        logger.info(f"   🔍 /ping: hops={ctx.hops}, маршрут не найден в кэше")
    return f"🏓 pong ({route_info})"


def _resolve_node_name(mc: Any, prefix: str) -> str:
    contact = mc.get_contact_by_key_prefix(prefix)
    logger.info(f"_resolve_node_name: prefix={prefix}, contact={contact}")
    if contact:
        name = contact.get("adv_name")
        if name:
            return name
    return prefix


async def _pingn(ctx: Context) -> str | None:
    if ctx.hops == 0:
        route_info = "Direct 📡"
    elif ctx.route_data and ctx.route_data.get('path_len'):
        path = ctx.route_data.get('path', '')
        path_len = ctx.route_data.get('path_len', ctx.hops)

        step = len(path) // path_len

        addrs = [_resolve_node_name(ctx.mc, path[i:i+step]) for i in range(0, len(path), step)]
        route_info = f"{path_len}🐇: {'>'.join(addrs)}"
        logger.info(f"   🔍 /pingn: route={ctx.route_data}, info={route_info}")
    else:
        route_info = f"{ctx.hops}🐇"
        logger.info(f"   🔍 /pingn: hops={ctx.hops}, маршрут не найден в кэше")
    return f"🏓 pong ({route_info})"


# Справка по командам: иконка + имя для общего "/help" и подробное описание
# (укладывается в 130 байт - лимит одного LoRa-сообщения) для "/help <команда>".
# Ключ - основное имя команды; алиасы перечислены в описании отдельно.
# Часть команд (см. _help.skip) не выводится в кратком списке, но остаётся
# доступной через "/help <команда>" - служебные (/test*) и те, что не влезли
# бы в лимит краткого списка (/moon, /mercury, /doomsday, /weathernow).
HELP_INFO: dict[str, dict[str, str]] = {
    "/ping": {
        "icon": "🏓",
        "long": "🏓 /ping - проверка связи, маршрут (Direct или 🐇).",
    },
    "/pingn": {
        "icon": "🏓",
        "long": "🏓 /pingn - как /ping, но 🐇 с именами узлов.",
    },
    "/weather": {
        "icon": "🌤",
        "long": "🌤 /weather <город> - текущая погода (OpenWeatherMap, без города - Омск).",
    },
    "/weather2": {
        "icon": "🌤",
        "long": "🌤 /weather2 <город> - погода (Open-Meteo, без города - Омск).",
    },
    "/traffic": {
        "icon": "🚗",
        "long": "🚗 /traffic - балл пробок в Омске (ngs55.ru).",
    },
    "/fuel": {
        "icon": "⛽",
        "long": "⛽ /fuel - цены на бензин Газпром",
    },
    "/rate": {
        "icon": "💱",
        "long": "💱 /rate (/kurs) - курсы USD/EUR/CNY/KZT к рублю по ЦБ РФ. /rate 65 USD - пересчёт суммы в рубли, /rate 65 USD EUR - в другую валюту.",
    },
    "/ver": {
        "icon": "🆕",
        "long": "🆕 /ver (/version) - свежие версии прошивок MeshCore, EasySkyMesh, YaziFW, ommesh-fw и приложений.",
    },
    "/botver": {
        "icon": "🤖",
        "long": "🤖 /botver - версия самого бота и дата её запуска.",
    },
    "/moon": {
        "icon": "🌔",
        "long": "🌔 /moon (/luna) - фаза Луны, восход/заход, ближайшие пол./новолуние.",
    },
    "/mercury": {
        "icon": "☿",
        "long": "☿ /mercury (/merc, /retro) - идёт ли ретро Меркурия и когда ближайшая.",
    },
    "/sun": {
        "icon": "☀",
        "long": "☀ /sun - восход/заход Солнца и длина дня сегодня.",
    },
    "/help": {
        "icon": "❓",
        "long": "❓ /help [команда] - список команд или справка по одной.",
    },
    "/doomsday": {
        "icon": "🕛",
        "long": "🕛 /doomsday - Часы Судного дня: сколько до полуночи (thebulletin.org).",
    },
    "/uvb": {
        "icon": "📻",
        "long": "📻 /uvb (/uvb76, /buzzer) - последнее сообщение УВБ-76 (t.me/uvb76logs).",
    },
    "/weathernow": {
        "icon": "🌤",
        "long": "🌤 /weathernow - шлёт дневной прогноз погоды в канал погоды.",
    },
    "/test": {
        "icon": "🔧",
        "long": "🔧 /test - служебная: проверка разбиения длинного ответа на части.",
    },
    "/test2": {
        "icon": "🔧",
        "long": "🔧 /test2 - служебная: резолв имени узла по ключу отправителя (личка).",
    },
    "/test3": {
        "icon": "🔧",
        "long": "🔧 /test3 - служебная: резолв имени узла по имени отправителя (канал).",
    },
}

# Алиасы команд -> основное имя, по которому ищется описание в HELP_INFO.
_HELP_ALIASES: dict[str, str] = {
    "/kurs": "/rate",
    "/gas": "/fuel",
    "/benz": "/fuel",
    "/version": "/ver",
    "/versions": "/ver",
    "/luna": "/moon",
    "/merc": "/mercury",
    "/retro": "/mercury",
    "/uvb76": "/uvb",
    "/buzzer": "/uvb",
}


# Команды, не показываемые в кратком "/help" (не влезают в лимит одного
# LoRa-сообщения или служебные), но доступные через "/help <команда>"
# и полностью - через "/helpex".
_HELP_SKIP_SHORT = {"/moon", "/mercury", "/sun", "/help", "/doomsday", "/weathernow", "/test", "/test2", "/test3"}


async def _help(ctx: Context) -> str | None:
    query = ctx.args.strip()
    if not query:
        items = " ".join(f"{info['icon']}{name}" for name, info in HELP_INFO.items()
                          if name not in _HELP_SKIP_SHORT)
        return items + "\n/help COMMAND"

    name = query.split()[0].lower()
    if not name.startswith("/"):
        name = "/" + name
    name = _HELP_ALIASES.get(name, name)

    info = HELP_INFO.get(name)
    if info is None:
        return f"❓ Команда «{query}» не найдена. /help - список всех команд."
    return info["long"]


async def _helpex(ctx: Context) -> str | None:
    return "\n".join(info["long"] for info in HELP_INFO.values())


async def _traffic(ctx: Context) -> str | None:
    return await get_traffic_omsk()


async def _fuel(ctx: Context) -> str | None:
    fuel = ctx.config.get("fuel", {})
    return await get_fuel(tz_offset=fuel.get("timezone_offset_hours", 6.0))


async def _rate(ctx: Context) -> str | None:
    if ctx.args.strip():
        return await convert_currency(ctx.args)
    return await get_rates()


async def _ver(ctx: Context) -> str | None:
    return await get_latest_versions()


async def _botver(ctx: Context) -> str | None:
    # Версия самого бота — отдельной командой: в ответе /ver на неё не хватает
    # места в одном сообщении.
    return f"🤖 Бот {BOT_VERSION} от {deployed_at():%d.%m.%Y}"


async def _agentver(ctx: Context) -> str | None:
    # Установленная версия агента Ommesh. Не в HELP_INFO — намеренно скрытая команда.
    return await get_agent_version()


async def _moon(ctx: Context) -> str | None:
    moon = ctx.config.get("moon", {})
    return await get_moon(
        lat=moon.get("lat", OMSK_LAT),
        lon=moon.get("lon", OMSK_LON),
        tz_offset=moon.get("timezone_offset_hours", 6.0),
    )


async def _mercury(ctx: Context) -> str | None:
    mercury = ctx.config.get("mercury", {})
    return await get_mercury(
        tz_offset=mercury.get("timezone_offset_hours", 6.0),
    )


async def _sun(ctx: Context) -> str | None:
    moon = ctx.config.get("moon", {})
    return await get_sun(
        lat=moon.get("lat", OMSK_LAT),
        lon=moon.get("lon", OMSK_LON),
        tz_offset=moon.get("timezone_offset_hours", 6.0),
    )


async def _doomsday(ctx: Context) -> str | None:
    return await get_doomsday()


async def _uvb(ctx: Context) -> str | None:
    return await get_uvb76()


async def _weather(ctx: Context) -> str | None:
    if not ctx.weather_api_key:
        return "❌ API ключ погоды не настроен"
    city = from_lat(ctx.args) if ctx.args else "Omsk"
    result = await get_weather(city, ctx.weather_api_key, ctx.config.get("openmeteo", {}).get("proxy"))
    logger.info(f"   🌤 Погода для «{city}» получена")
    return result


async def _weathernow(ctx: Context) -> str | None:
    if not ctx.weather_api_key:
        return "❌ API ключ погоды не настроен"
    wb = ctx.config.get("weather_broadcast", {})
    city = wb.get("city", "Omsk")
    channel_idx = wb.get("channel_idx", 2)
    try:
        proxy = ctx.config.get("openmeteo", {}).get("proxy")
        forecast = to_lat(await get_daily_forecast(city, ctx.weather_api_key, proxy))
        await ctx.mc.commands.send_chan_msg(channel_idx, forecast)
        logger.info(f"   📤 /weathernow: отправлено в канал {channel_idx}: {forecast}")
    except Exception as e:
        return f"❌ Ошибка: {e}"
    return None

async def _weather2(ctx: Context) -> str | None:
    city = from_lat(ctx.args)
    proxy = ctx.config.get("openmeteo", {}).get("proxy")
    try:
        result = (await openmeteo_get_weather(proxy=proxy) if not city
                  else await openmeteo_get_weather(city, proxy=proxy))
    except requests.RequestException as e:
        logger.warning(f"   🌤 Open-Meteo недоступен: {e}")
        return "❌ Open-Meteo недоступен"
    logger.info(f"   🌤 Погода для «{city}» получена: {result}")
    return str(result)

async def _test(ctx: Context) -> str | None: 
    return "Very long string to test splitting!!! Очень длинная строка чтобы проверить разбиение на несколько сообщений! УРА УРА :) 😁 😁 😁"

async def _test3(ctx: Context) -> str | None:
    # В канале ключа отправителя нет в протоколе — резолвим по имени
    # (adv_name), которое отправитель сам вписал в текст "Имя: сообщение".
    # Это эвристика по нику, а не крипто-идентификация: при совпадении
    # имён у разных контактов результат может быть неверным.
    sender_name = ctx.sender_name
    if not sender_name:
        return "❌ Имя отправителя не найдено (команда рассчитана на канал)"
    contact = ctx.mc.get_contact_by_name(sender_name)
    if not contact:
        return f"❌ Контакт «{sender_name}» не найден"
    key = contact.get("public_key", "")
    key1, key2 = key[:2], key[:4]
    return f"{sender_name} → {key1} → {_resolve_node_name(ctx.mc, key1)}\n{key2} → {_resolve_node_name(ctx.mc, key2)}"


async def _test2(ctx: Context) -> str | None:
    key = ctx.sender_key
    if not key:
        return f"Key unknown, try in private\ntest resolve: b93a → {_resolve_node_name(ctx.mc, "b93a")}\nb9 → {_resolve_node_name(ctx.mc, "b9")}"
    key1 = key[:2]
    key2 = key[:4]
    key3 = key[:6]
    return f"{key1} → {_resolve_node_name(ctx.mc, key1)}\n{key2} → {_resolve_node_name(ctx.mc, key2)}\n{key3} → {_resolve_node_name(ctx.mc, key3)}"


# Пасхалка /nudes: случайная ASCII-«фотка» - без подписи или с подписью.
# Всё в одну строку (перед ответом в канале встаёт «@[отправитель] », многострочный
# рисунок съехал бы) и не длиннее ~90 байт, чтобы вместе с обращением влезть
# в одно LoRa-сообщение (130 байт). В подписях "{}" - место картинки.

# Картинка -> подписи, которые подходят только к ней.
_NUDES_PICS: dict[str, list[str]] = {
    "( . )( . )": [],
    "( o )( o )": ["{} - удивлённые"],
    "(.)(.)": ["{} - компактная версия под LoRa"],
    "( • )( • )": [],
    "( . Y . )": ["{} - push-up"],
    "( * )( * )": ["{} - звёздочки от цензуры"],
    "(  .  )(  .  )": ["{} - XXL"],
    "( ^ )( ^ )": ["{} - холодно в эфире"],
    "( - )( - )": ["{} - спят, не буди"],
    "(o)(O)": ["{} - асимметрия, зато настоящие"],
    "[ . ][ . ]": ["{} - квадратные, это ж LoRa"],
    "(  )(  )": ["{} - соски не пролезли в MTU"],
    "(_|_)": ["{} - вид сзади"],
    "(‿ˠ‿)": ["{} - вид сзади, дубль два"],
    "(‿|‿)": ["{} - на велотренажёре"],
    "( Y )": ["{} - остальное зацензурено", "{} - бикини не пролезло в MTU"],
    "( | )": ["{} - узкая полоса пропускания"],
    "( . )( . ) )( ( Y )": ["{} - в полный рост"],
    "(.)(.)  ( Y )  (‿|‿)": ["{} - три ракурса за один пакет"],
    "( . )( . ) + ( Y )": ["{} - полный комплект"],
}

# Подписи, которые подходят к любой картинке.
_NUDES_CAPTIONS: list[str] = [
    "{} - сжато SF12, качество так себе",
    "{} - TTL истёк, остальное не долетело",
    "{} - 3 хопа, ретрансляторы всё видели",
    "{} - отправлено flood'ом, видели все",
    "{} - шифровано, но ретрансляторы подглядывают",
    "{} - RSSI -120, чётче не будет",
    "{} - пока батарея не села",
    "{} - 1 хоп, свежак",
    "{} - снято с ретранслятора на крыше",
    "Пропускная способность 1 кбит/с. Держи: {}",
    "Только никому: {}",
    "Админ канала одобрил: {}",
]

# Готовые шутки целиком - подпись к ним не добавляется.
_NUDES_FIXED: list[str] = [
    "Загрузка 18+... ▓▓▓▓░░ 67% ( . )(",
]


# Картинки, понятные только со своей подписью: без подписи или с общей - не в тему.
_NUDES_OWN_CAPTION_ONLY: set[str] = {"[ . ][ . ]", "(  )(  )"}


async def _nudes(ctx: Context) -> str | None:
    pick = random.choice([*_NUDES_PICS, *_NUDES_FIXED])
    if pick in _NUDES_FIXED:
        return pick
    if pick in _NUDES_OWN_CAPTION_ONLY:
        return random.choice(_NUDES_PICS[pick]).format(pick)
    if random.random() < 1 / 3:
        return pick
    return random.choice(_NUDES_PICS[pick] + _NUDES_CAPTIONS).format(pick)


COMMANDS: dict[str, Callable[..., Coroutine]] = {
    "/ping": _ping,
    "/pingn": _pingn,
    "/help": _help,
    "/helpex": _helpex,
    "/weather": _weather,
    "/weathernow": _weathernow,
    "/traffic": _traffic,
    "/fuel": _fuel,
    "/gas": _fuel,
    "/benz": _fuel,
    "/rate": _rate,
    "/kurs": _rate,
    "/ver": _ver,
    "/version": _ver,
    "/versions": _ver,
    "/botver": _botver,
    "/agentver": _agentver,
    "/moon": _moon,
    "/luna": _moon,
    "/mercury": _mercury,
    "/merc": _mercury,
    "/retro": _mercury,
    "/sun": _sun,
    "/doomsday": _doomsday,
    "/uvb": _uvb,
    "/uvb76": _uvb,
    "/buzzer": _uvb,
    "/test": _test,
    "/test2": _test2,
    "/test3": _test3,
    "/weather2": _weather2,
    "/nudes": _nudes,
    "/nude": _nudes,
    "/noodes": _nudes,
    "/noode": _nudes,
    "/титюшки": _nudes,
}

# Команды, ответ на которые в канале уходит без обращения «@[отправитель]»:
# ответ /ver — по строке на источник, и с обращением не влез бы в одно сообщение;
# список команд /help тоже упирается в лимит одного сообщения.
UNADDRESSED_COMMANDS = {"/ver", "/version", "/versions", "/help"}


def is_unaddressed(text: str) -> bool:
    parts = text.split(None, 1)
    return bool(parts) and parts[0] in UNADDRESSED_COMMANDS


# Фразы без "/", на которые бот отвечает фиксированным текстом.
# Ключ - фраза в нижнем регистре, сравнивается без учёта регистра и лишних пробелов.
PHRASES: dict[str, str] = {
    "ping epta": "Zdarova zaebal 👋",
}


# Реакции на слово «так» (сообщение целиком — «так», «Так!», «так?..»). Случайная.
# Саму «так» в списке не держать: ответ другого бота зациклил бы переписку.
TAK_REPLIES = [
    "как?",
    "хренак?",
    "а как не так?",
    "так-так-так...",
    "ну так и?",
    "так что?",
    "чо так?",
    "так точно!",
    "так-с?",
    "почему так?",
    "какого хрена так?",
    "так, блин, дальше что?",
    "ну и хули так?",
    "так, сука, а смысл?",
    "чё за так?",
    "ёпта, так что дальше?",
    "хренасе так",
    "так тебе и надо",
]

# «так» в русской раскладке, то же в английской (т=n, а=f, к=r) и целиком латинскими
# двойниками («TaK» — заглавная К превращается в K, слово без единой кириллической буквы)
_TAK_WORDS = {"так", "nfr", "tak"}
# Всё небуквенное (знаки, эмодзи, цифры, пробелы, `_`) по краям срезается
_TAK_EDGES = re.compile(r"^[\W\d_]+|[\W\d_]+$")


def is_tak(text: str) -> bool:
    """Сообщение — слово «так» (любой регистр, любая раскладка, небуквенные символы по краям не мешают)."""
    # from_lat: клиенты сети подменяют часть кириллицы латинскими двойниками («Taк», «тAк»)
    return _TAK_EDGES.sub("", from_lat(text).lower()) in _TAK_WORDS


def is_command(text: str) -> bool:
    """Бот распознает текст как команду или фразу (то есть собирается отвечать)."""
    if is_tak(text):
        return True
    if " ".join(text.lower().split()) in PHRASES:
        return True
    parts = text.split(None, 1)
    return bool(parts) and parts[0] in COMMANDS


async def dispatch(text: str, *, hops: int, route_data: dict | None,
                   weather_api_key: str, config: dict, mc: Any,
                   sender_key: str = "", sender_name: str = "") -> str | None:
    if is_tak(text):
        return random.choice(TAK_REPLIES)
    phrase_reply = PHRASES.get(" ".join(text.lower().split()))
    if phrase_reply is not None:
        return phrase_reply
    if not text.startswith('/'):
        return None
    parts = text.split(None, 1)
    cmd, args = parts[0], (parts[1] if len(parts) > 1 else "")
    handler = COMMANDS.get(cmd)
    if handler is None:
        return None

    logger.info(f"route_data = {route_data}")

    ctx = Context(
        text=text, args=args, hops=hops, route_data=route_data,
        weather_api_key=weather_api_key, config=config, mc=mc,
        sender_key=sender_key, sender_name=sender_name,
    )

    result = await handler(ctx)

    return result
