#!/usr/bin/env python3
import asyncio
import glob
import io
import logging
import os
import platform
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from meshcore import MeshCore, SerialConnection, TCPConnection, events

from core.botver import BOT_VERSION, deployed_at
from core.blacklist import BLACKLIST_REPLY, WatchedBlacklist, is_blacklisted
from core.commands import dispatch, is_command, is_tak, is_unaddressed
from core.echo import send_until_heard, track_own_sends
from core.contacts import (
    contacts_cleanup_scheduler,
    ensure_auto_add_contacts,
    subscribe_contact_events,
)
from core.moon import OMSK_LAT, OMSK_LON
from core.msgsplit import split_msg, str_byte_len
from core.telemetry import telemetry_scheduler
from core.telemetry_settings import MIN_INTERVAL_SECONDS
from core.traffic import traffic_broadcast_scheduler
from core.uvb76 import uvb76_broadcast_scheduler
from core.versions import SOURCES as versions_sources, versions_broadcast_scheduler
from core.weather import to_lat, weather_broadcast_scheduler

load_dotenv()

# stdout/stderr при перенаправлении в файл на Windows наследуют системную
# кодировку (cp1251) вместо UTF-8, из-за чего логирование эмодзи роняет
# UnicodeEncodeError внутри logging (перехватывается, но строка теряется).
if isinstance(sys.stderr, io.TextIOWrapper):
    sys.stderr.reconfigure(encoding='utf-8', errors='backslashreplace')
if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding='utf-8', errors='backslashreplace')

log_filename = datetime.now().strftime('bot_%Y.%m.%d_%H-%M-%S.log')

LOG_KEEP_DAYS_DEFAULT = 7

# Сколько суток хранить bot_*.log; 0 — не удалять вовсе. Логгер ещё не
# настроен, поэтому предупреждение о кривом значении откладываем до basicConfig.
_log_keep_days_warning = None
_raw_log_keep_days = os.environ.get("LOG_KEEP_DAYS", str(LOG_KEEP_DAYS_DEFAULT))
try:
    LOG_KEEP_DAYS = int(_raw_log_keep_days.strip())
    if LOG_KEEP_DAYS < 0:
        raise ValueError
except ValueError:
    _log_keep_days_warning = (
        f"⚠️  LOG_KEEP_DAYS={_raw_log_keep_days!r} не разобрать "
        f"(ожидается целое число суток >= 0), использую {LOG_KEEP_DAYS_DEFAULT}"
    )
    LOG_KEEP_DAYS = LOG_KEEP_DAYS_DEFAULT

LOG_MAX_AGE_SECONDS = LOG_KEEP_DAYS * 24 * 60 * 60

# Страховочный опрос очереди сообщений ноды: библиотека забирает их только по push
# MESSAGES_WAITING, и потерянный push оставляет сообщение на ноде до следующего.
MESSAGE_POLL_INTERVAL_SECONDS = 10


def cleanup_old_logs(max_age_seconds: int = LOG_MAX_AGE_SECONDS) -> list[str]:
    """Удаляет старые bot_*.log, возвращает имена удалённых файлов."""
    deleted = []
    if max_age_seconds <= 0:
        return deleted
    now = time.time()
    for path in sorted(glob.glob('bot_*.log')):
        try:
            if now - os.path.getmtime(path) > max_age_seconds:
                os.remove(path)
                deleted.append(path)
        except OSError:
            pass
    return deleted


# Логгер ещё не настроен — результат чистки пишем в лог после basicConfig.
_deleted_logs = cleanup_old_logs()

logging.basicConfig(
    level=logging.INFO,
    format='[%(asctime)s.%(msecs)03d] - %(message)s',
    datefmt='%Y.%m.%d %H:%M:%S',
    handlers=[
        logging.FileHandler(log_filename, encoding='utf-8'),
        logging.StreamHandler()
    ],
    force=True
)
logger = logging.getLogger(__name__)
if _log_keep_days_warning:
    logger.warning(_log_keep_days_warning)
if LOG_KEEP_DAYS > 0:
    if _deleted_logs:
        logger.info(
            f"🧹 Удалено старых логов (старше {LOG_KEEP_DAYS} сут): "
            f"{len(_deleted_logs)}: {', '.join(_deleted_logs)}"
        )
    else:
        logger.info(f"🧹 Старых логов (старше {LOG_KEEP_DAYS} сут) нет, удалять нечего")

# Подробные логи сырых payload'ов (RX_LOG_DATA, входящие сообщения) — для отладки
# маршрутов. Шумные: RX_LOG_DATA приходит на каждый услышанный пакет.
LOG_VERBOSE = os.environ.get("LOG_VERBOSE", "0").strip().lower() in ("1", "true", "yes", "on")


def test_split():
    msg = "😀 😀 😀 test 1 test2 test3 testttt\ntt\ntt\n"
    result = split_msg(msg, "SenderName", 25)
    for part in result:
        print(f"{part}    ({str_byte_len(part)} bytes)")
    result = split_msg(msg, "", 25)
    for part in result:
        print(f"{part}    ({str_byte_len(part)} bytes)")


_INTERVAL_UNITS = {"m": 60, "h": 3600, "d": 86400}
_VERSIONS_INTERVAL_DEFAULT = "24h"


def _parse_interval_seconds(raw: str) -> int | None:
    """`30m`/`2h`/`3d` -> секунды. Голое число — часы (обратная совместимость).

    Возвращает None, если значение не разобрать — вызывающая сторона решает,
    что с этим делать.
    """
    text = raw.strip().lower()
    if not text:
        return None
    unit = _INTERVAL_UNITS.get(text[-1])
    number, multiplier = (text[:-1], unit) if unit else (text, 3600)
    try:
        value = int(number)
    except ValueError:
        return None
    if value < 0:
        return None
    return value * multiplier


def _version_interval_seconds(key: str) -> int:
    """Интервал проверки версии источника в секундах из env.

    Формат — число с суффиксом `m`/`h`/`d` (`30m`, `2h`, `3d`); число без
    суффикса понимается как часы, поэтому прежние `VERSIONS_*=24` работают
    как раньше. По умолчанию 24 часа. Нечитаемое и отрицательное значение —
    ошибка конфигурации, подменяется умолчанием с предупреждением. Ноль
    оставляем как есть: это осмысленное «не проверять этот источник».
    """
    name = f"VERSIONS_{key.upper()}_INTERVAL"
    raw = os.environ.get(name)
    if raw is None:
        # Прежнее имя переменной — чтобы не ломать уже настроенные .env.
        legacy = f"{name}_HOURS"
        raw = os.environ.get(legacy)
        if raw is not None:
            name = legacy
    if raw is None:
        raw = _VERSIONS_INTERVAL_DEFAULT

    seconds = _parse_interval_seconds(raw)
    if seconds is None:
        logger.warning(
            f"⚠️  {name}={raw!r} не разобрать (ожидается 30m/2h/3d), "
            f"использую {_VERSIONS_INTERVAL_DEFAULT}"
        )
        return _parse_interval_seconds(_VERSIONS_INTERVAL_DEFAULT)
    return seconds


def _versions_announce_on_start() -> set[str]:
    """`VERSIONS_ANNOUNCE_ON_START=ommesh,app` -> {"ommesh", "app"}.

    Пусто или не задано — ничего. Неизвестный ключ пропускается с
    предупреждением, чтобы опечатка не прошла молча.
    """
    raw = os.environ.get("VERSIONS_ANNOUNCE_ON_START", "")
    keys = set()
    for key in (part.strip().lower() for part in raw.split(",")):
        if not key:
            continue
        if key not in versions_sources:
            logger.warning(
                f"⚠️  VERSIONS_ANNOUNCE_ON_START: неизвестный источник {key!r}, "
                f"известны: {', '.join(versions_sources)}"
            )
            continue
        keys.add(key)
    return keys


# Переподключение при потере COM-порта: столько попыток подряд с таким
# интервалом, после чего бот останавливается. Умолчания для одноимённых env.
RECONNECT_ATTEMPTS_DEFAULT = 10
RECONNECT_DELAY_SECONDS_DEFAULT = 15


def _positive_int_env(name: str, default: int) -> int:
    """Целое >= 1 из env; нечитаемое или меньше 1 — умолчание с предупреждением."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(raw.strip())
        if value < 1:
            raise ValueError
    except ValueError:
        logger.warning(f"⚠️  {name}={raw!r} некорректно (ожидается целое >= 1), использую {default}")
        return default
    return value


CONTACTS_MAX_AGE_DAYS_DEFAULT = 30
CONTACTS_CLEANUP_INTERVAL_DEFAULT = "7d"


def _contacts_cleanup_settings() -> dict:
    """Чистка контактов из env: возраст в сутках и интервал `30m`/`2h`/`7d`.

    Ноль в любом из параметров отключает чистку; нечитаемое и отрицательное
    значение — умолчание с предупреждением.
    """
    raw_age = os.environ.get("CONTACTS_MAX_AGE_DAYS", str(CONTACTS_MAX_AGE_DAYS_DEFAULT))
    try:
        max_age_days = int(raw_age.strip())
        if max_age_days < 0:
            raise ValueError
    except ValueError:
        logger.warning(
            f"⚠️  CONTACTS_MAX_AGE_DAYS={raw_age!r} некорректно (ожидается целое >= 0), "
            f"использую {CONTACTS_MAX_AGE_DAYS_DEFAULT}"
        )
        max_age_days = CONTACTS_MAX_AGE_DAYS_DEFAULT

    raw_interval = os.environ.get("CONTACTS_CLEANUP_INTERVAL", CONTACTS_CLEANUP_INTERVAL_DEFAULT)
    interval_seconds = _parse_interval_seconds(raw_interval)
    if interval_seconds is None:
        logger.warning(
            f"⚠️  CONTACTS_CLEANUP_INTERVAL={raw_interval!r} не разобрать (ожидается 30m/2h/7d), "
            f"использую {CONTACTS_CLEANUP_INTERVAL_DEFAULT}"
        )
        interval_seconds = _parse_interval_seconds(CONTACTS_CLEANUP_INTERVAL_DEFAULT)

    return {"max_age_days": max_age_days, "interval_seconds": interval_seconds}


UVB76_DAY_INTERVAL_DEFAULT = "15m"
UVB76_NIGHT_INTERVAL_DEFAULT = "60m"
UVB76_DAILY_TIME_DEFAULT = "15:00"
# Чаще не опрашиваем: канал и так выкладывает сообщения с задержкой, а
# страница зеркала — чужой сайт.
UVB76_MIN_INTERVAL_SECONDS = 5 * 60


def _uvb76_interval_seconds(name: str, default: str) -> int:
    """Интервал опроса УВБ-76 (`15m`/`1h`); 0 — отключить рассылку, меньше 5 минут
    зажимается до 5; нечитаемое — умолчание с предупреждением."""
    raw = os.environ.get(name, default)
    seconds = _parse_interval_seconds(raw)
    if seconds is None:
        logger.warning(f"⚠️  {name}={raw!r} не разобрать (ожидается 15m/1h), использую {default}")
        seconds = _parse_interval_seconds(default)
    if seconds == 0:
        return 0
    return max(UVB76_MIN_INTERVAL_SECONDS, seconds)


def _uvb76_daily_time() -> tuple[int, int] | None:
    """`UVB76_DAILY_TIME=15:00` (местное время) -> (15, 0); пусто — без напоминания."""
    raw = os.environ.get("UVB76_DAILY_TIME", UVB76_DAILY_TIME_DEFAULT).strip()
    if not raw:
        return None
    try:
        hour, minute = (int(part) for part in raw.split(":"))
        if not (0 <= hour < 24 and 0 <= minute < 60):
            raise ValueError
    except ValueError:
        logger.warning(f"⚠️  UVB76_DAILY_TIME={raw!r} не разобрать (ожидается ЧЧ:ММ), "
                       f"использую {UVB76_DAILY_TIME_DEFAULT}")
        hour, minute = (int(part) for part in UVB76_DAILY_TIME_DEFAULT.split(":"))
    return hour, minute


TELEMETRY_INTERVAL_DEFAULT = "1h"
# Чаще не опрашиваем: каждый опрос — несколько пакетов в общем эфире.
TELEMETRY_MIN_INTERVAL_SECONDS = MIN_INTERVAL_SECONDS


def _telemetry_settings() -> dict:
    """Опрос телеметрии своих нод из env (см. core/telemetry.py).

    `TELEMETRY_NODES` — имена нод через запятую, как в контактах бота; пусто —
    опрос выключен. `TELEMETRY_INTERVAL` — `30m`/`1h`/`2h` (по умолчанию час, меньше
    10 минут зажимается до 10, 0 — выключить). Нечитаемое значение — умолчание
    с предупреждением. Это значения «по умолчанию»: то, что сохранено с веб-страницы
    (таблица `setting` в базе телеметрии), приоритетнее и применяется на лету.
    """
    def non_negative_number(name: str, default: float) -> float:
        raw = os.environ.get(name)
        if raw is None or not raw.strip():
            return default
        try:
            value = float(raw.strip())
            if value < 0:
                raise ValueError
        except ValueError:
            logger.warning(f"⚠️  {name}={raw!r} некорректно (ожидается число >= 0), использую {default:g}")
            return default
        return value

    names = [part.strip() for part in os.environ.get("TELEMETRY_NODES", "").split(",") if part.strip()]
    raw_interval = os.environ.get("TELEMETRY_INTERVAL", TELEMETRY_INTERVAL_DEFAULT)
    interval = _parse_interval_seconds(raw_interval)
    if interval is None:
        logger.warning(f"⚠️  TELEMETRY_INTERVAL={raw_interval!r} не разобрать (ожидается 30m/1h/2h), "
                       f"использую {TELEMETRY_INTERVAL_DEFAULT}")
        interval = _parse_interval_seconds(TELEMETRY_INTERVAL_DEFAULT)
    if interval and interval < TELEMETRY_MIN_INTERVAL_SECONDS:
        logger.warning(f"⚠️  TELEMETRY_INTERVAL={raw_interval!r} меньше 10 минут, использую 10m")
        interval = TELEMETRY_MIN_INTERVAL_SECONDS
    db_path = os.environ.get("TELEMETRY_DB", "telemetry.db").strip() or "telemetry.db"
    if not os.path.isabs(db_path):
        db_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), db_path)
    return {
        "nodes": names,
        "interval_seconds": interval,
        "retries": int(non_negative_number("TELEMETRY_RETRIES", 3)),
        "retry_delay_seconds": non_negative_number("TELEMETRY_RETRY_DELAY_SECONDS", 15),
        "min_gap_seconds": non_negative_number("TELEMETRY_MIN_GAP_SECONDS", 120),
        "low_battery_v": non_negative_number("TELEMETRY_LOW_BATT_V", 3.5),
        "db_path": db_path,
    }


def _channel_key(name: str) -> str:
    """Имя канала для сравнения: без `#` в начале и без учёта регистра (`#Flood` == `flood`)."""
    return name.strip().lstrip("#").strip().lower()


def _tak_only_channels() -> dict:
    """`TAK_ONLY_CHANNELS` — каналы через запятую, где бот реагирует только на «так»
    (остальные команды там игнорируются). Элемент — номер (`4`) или имя канала на ноде
    (`#flood` или `flood`, без учёта регистра). Номера канала по имени узнаются при старте
    сессии (`resolve_tak_only_channels`). Возвращает `{"idx": set[int], "names": set[str]}`."""
    idx: set[int] = set()
    names: set[str] = set()
    for part in os.environ.get("TAK_ONLY_CHANNELS", "").split(","):
        part = part.strip()
        if not part:
            continue
        if part.isdigit():
            idx.add(int(part))
        elif _channel_key(part):
            names.add(_channel_key(part))
    if idx or names:
        logger.info(f"💬 Каналы только для «так»: номера {sorted(idx) or '—'}, имена {sorted(names) or '—'}")
    return {"idx": idx, "names": names}


def resolve_tak_only_channels(config: dict, channel_names: dict[int, str]) -> None:
    """Собрать итоговый набор номеров каналов «только так»: заданные номера плюс каналы
    ноды, чьё имя указано в `TAK_ONLY_CHANNELS`. Вызывается в начале каждой сессии."""
    spec = config["tak_only_spec"]
    resolved = set(spec["idx"])
    found: set[str] = set()
    for channel_idx, name in channel_names.items():
        if _channel_key(name) in spec["names"]:
            resolved.add(channel_idx)
            found.add(_channel_key(name))
            logger.info(f"💬 Канал «{name}» ({channel_idx}) — только «так»")
    for missing in sorted(spec["names"] - found):
        logger.warning(f"⚠️  TAK_ONLY_CHANNELS: канала «{missing}» нет на ноде, пропускаю")
    config["tak_only_idx"] = resolved


class DeviceDisconnected(Exception):
    """Связь с устройством по COM-порту потеряна посреди работы бота."""


def load_settings():
    port = os.environ["MESHCORE_PORT"]
    weather_api_key = os.environ.get("OPENWEATHERMAP_API_KEY", "")
    config = {
        "openweathermap_api_key": weather_api_key,
        "weather_broadcast": {
            "city": os.environ.get("WEATHER_CITY", "Omsk"),
            "channel_idx": int(os.environ.get("WEATHER_CHANNEL_IDX", "3")),
            "hour": int(os.environ.get("WEATHER_HOUR", "7")),
            "minute": int(os.environ.get("WEATHER_MINUTE", "30")),
            "timezone_offset_hours": int(os.environ.get("WEATHER_TIMEZONE_OFFSET", "6")),
        },
        # Проверка балла пробок с интервалом (не чаще раза в 5 минут —
        # traffic_broadcast_scheduler это гарантирует сам, max(5, ...)),
        # в канал уходит только при изменении значения. TRAFFIC_INTERVAL_MINUTES=0
        # отключает проверку целиком.
        "traffic_broadcast": {
            "channel_idx": int(os.environ.get("TRAFFIC_CHANNEL_IDX", "3")),
            "interval_minutes": int(os.environ.get("TRAFFIC_INTERVAL_MINUTES", "60")),
            "hour_from": int(os.environ.get("TRAFFIC_HOUR_FROM", "7")),
            "hour_to": int(os.environ.get("TRAFFIC_HOUR_TO", "19")),
        },
        # Восход/заход Луны зависят от места, фаза — нет. Часовой пояс общий
        # с прогнозом погоды: узел стоит в одной точке.
        "moon": {
            "lat": float(os.environ.get("MOON_LAT", str(OMSK_LAT))),
            "lon": float(os.environ.get("MOON_LON", str(OMSK_LON))),
            "timezone_offset_hours": int(os.environ.get("WEATHER_TIMEZONE_OFFSET", "6")),
        },
        # HTTP-прокси только для запросов Open-Meteo (/weather2): api.open-meteo.com
        # недоступен из сети M18 напрямую. Не задан — запросы идут без прокси.
        "openmeteo": {
            "proxy": os.environ.get("OPENMETEO_PROXY", "").strip() or None,
        },
        # Часовой пояс для времени обновления цен в /fuel (API отдаёт UTC).
        "fuel": {
            "timezone_offset_hours": int(os.environ.get("WEATHER_TIMEZONE_OFFSET", "6")),
        },
        # Ретрограда — геоцентрическое явление, одинаковое для всей Земли,
        # поэтому от места не зависит: нужен только часовой пояс вывода.
        "mercury": {
            "timezone_offset_hours": int(os.environ.get("WEATHER_TIMEZONE_OFFSET", "6")),
        },
        # Слежение за новыми релизами прошивок и приложений: каждый источник
        # проверяется со своим интервалом (`30m`/`2h`/`3d`), в канал уходит
        # только при смене версии. Канал и окно тишины общие. Интервал 0
        # отключает проверку конкретного источника.
        "versions_broadcast": {
            "channel_idx": int(os.environ.get("VERSIONS_CHANNEL_IDX", "3")),
            "hour_from": int(os.environ.get("VERSIONS_HOUR_FROM", "7")),
            "hour_to": int(os.environ.get("VERSIONS_HOUR_TO", "19")),
            # Необязательный второй канал: то же сообщение и следом ссылка на
            # скачивание. Не задан или пуст — ссылки не рассылаются.
            "link_channel_idx": (int(os.environ["VERSIONS_LINK_CHANNEL_IDX"])
                                 if os.environ.get("VERSIONS_LINK_CHANNEL_IDX", "").strip()
                                 else None),
            # Источники, чья текущая версия уходит в каналы при каждом старте
            # сессии безусловно — для проверки, что приходит.
            "announce_on_start": _versions_announce_on_start(),
            "interval_seconds": {
                key: _version_interval_seconds(key)
                for key in versions_sources
            },
        },
        # Удаление с ноды контактов, которых давно не слышно: при старте
        # сессии и затем с интервалом. Избранные не трогаются.
        "contacts_cleanup": _contacts_cleanup_settings(),
        "telemetry": _telemetry_settings(),
        # Блэклист нод: маски имён через запятую (`Wan*`, `?` — один символ, без учёта
        # регистра). Таким нодам бот на команды отвечает отказом. Пусто — блэклиста нет.
        # Перечитывается из .env при его изменении, без перезапуска бота.
        "blacklist": WatchedBlacklist(Path(__file__).resolve().parent / ".env",
                                      os.environ.get("BLACKLIST_NODES", "")),
        # Каналы, где бот реагирует только на слово «так», остальные команды игнорирует.
        # Заданное в env (номера и имена) и итоговые номера, собираемые в начале сессии.
        "tak_only_spec": _tak_only_channels(),
        "tak_only_idx": set(),
        # Канал, куда сообщать о каждом новом контакте на ноде. Не задан — не сообщать.
        "contacts_new_channel_idx": (int(os.environ["CONTACTS_NEW_CHANNEL_IDX"])
                                     if os.environ.get("CONTACTS_NEW_CHANNEL_IDX", "").strip()
                                     else None),
        # Канал, куда уходит приветствие новой ноде-компаньону (Public — 0). Не задан — без приветствия.
        "contacts_welcome_channel_idx": (int(os.environ["CONTACTS_WELCOME_CHANNEL_IDX"])
                                         if os.environ.get("CONTACTS_WELCOME_CHANNEL_IDX", "").strip()
                                         else None),
        # Канал, куда бот сообщает свою версию при запуске. Не задан — только лог.
        "bot_ver_channel_idx": (int(os.environ["BOT_VER_CHANNEL"])
                                if os.environ.get("BOT_VER_CHANNEL", "").strip()
                                else None),
        # Сообщения УВБ-76: новые — сразу, последнее — при старте и раз в сутки,
        # если нового не было. Канал не задан — только команда /uvb.
        "uvb76": {
            "channel_idx": (int(os.environ["UVB76_CHANNEL_IDX"])
                            if os.environ.get("UVB76_CHANNEL_IDX", "").strip()
                            else None),
            "day_interval_seconds": _uvb76_interval_seconds(
                "UVB76_DAY_INTERVAL", UVB76_DAY_INTERVAL_DEFAULT),
            "night_interval_seconds": _uvb76_interval_seconds(
                "UVB76_NIGHT_INTERVAL", UVB76_NIGHT_INTERVAL_DEFAULT),
            "daily_time": _uvb76_daily_time(),
            "timezone_offset_hours": int(os.environ.get("WEATHER_TIMEZONE_OFFSET", "6")),
        },
    }
    advert_interval_minutes = int(os.environ.get("ADVERT_INTERVAL_MINUTES", "30"))
    if advert_interval_minutes <= 0:
        logger.warning(
            f"⚠️  ADVERT_INTERVAL_MINUTES={advert_interval_minutes} некорректно, использую 30"
        )
        advert_interval_minutes = 30

    advert_flood_interval_hours = int(os.environ.get("ADVERT_FLOOD_INTERVAL_HOURS", "6"))
    if advert_flood_interval_hours <= 0:
        logger.warning(
            f"⚠️  ADVERT_FLOOD_INTERVAL_HOURS={advert_flood_interval_hours} некорректно, использую 6"
        )
        advert_flood_interval_hours = 6

    config["reconnect"] = {
        "attempts": _positive_int_env("RECONNECT_ATTEMPTS", RECONNECT_ATTEMPTS_DEFAULT),
        "delay_seconds": _positive_int_env("RECONNECT_DELAY_SECONDS", RECONNECT_DELAY_SECONDS_DEFAULT),
    }
    logger.info(
        f"🔁 Переподключение при обрыве {port}: до {config['reconnect']['attempts']} попыток "
        f"с интервалом {config['reconnect']['delay_seconds']} с "
        f"(RECONNECT_ATTEMPTS, RECONNECT_DELAY_SECONDS)"
    )

    return port, config, advert_interval_minutes, advert_flood_interval_hours


async def open_device(port: str) -> MeshCore:
    # То же, что MeshCore.create_serial(), но без утечки при неудаче: connect()
    # запускает задачу диспетчера событий до открытия порта и, если открытие
    # бросает исключение (порта нет в системе), её не останавливает — а объект
    # MeshCore create_serial() нам уже не вернёт. Задача висит, пока сборщик
    # мусора не удалит её с «Task was destroyed but it is pending!».
    # tcp://host:port — нода за мультиплексором (mux.py), а не напрямую по COM-порту.
    is_tcp = port.startswith("tcp://")
    if is_tcp:
        host, _, tcp_port = port[len("tcp://"):].rpartition(":")
        cx = TCPConnection(host, int(tcp_port))
    else:
        cx = SerialConnection(port, 115200, cx_dly=0.1)
    mc = MeshCore(cx)
    try:
        if await mc.connect() is None:
            raise ConnectionError("устройство не ответило на APP_START")
    except BaseException:
        try:
            await mc.disconnect()
            await mc.connection_manager.connection.disconnect()
        except Exception as e:
            logger.warning(f"⚠️  Ошибка при освобождении порта после неудачного подключения: {e!r}")
        raise
    if platform.system() == "Linux" and not is_tcp:
        await mc.connect()
    return mc


async def close_device(mc: MeshCore) -> None:
    try:
        await mc.stop_auto_message_fetching()
    except Exception as e:
        logger.warning(f"⚠️  stop_auto_message_fetching при отключении: {e!r}")
    try:
        await mc.disconnect()
        # После обрыва ConnectionManager уже считает себя отключённым и сам порт
        # не закрывает — закрываем транспорт напрямую, чтобы следующая попытка
        # не упёрлась в занятый COM-порт.
        await mc.connection_manager.connection.disconnect()
    except Exception as e:
        logger.warning(f"⚠️  Ошибка при отключении от устройства: {e!r}")
    logger.info("👋 Отключено от устройства")


async def sync_device_clock(mc: MeshCore) -> None:
    """Выставляет часы ноды по компьютеру.

    Нода без RTC после перезагрузки ведёт время с прошлой даты, пока его не
    выставит приложение. По этим часам она ставит метки своим advert'ам (узлы,
    уже слышавшие advert с более поздней меткой, отбрасывают такой как повтор)
    и lastmod контактам. Прошивка переводит часы только вперёд — время меньше
    текущего отвергает с ERR_CODE_ILLEGAL_ARG, так что убежавшие вперёд часы
    отсюда не исправить.
    """
    try:
        before = await mc.commands.get_time()
        device_time = None
        if before is not None and before.type != events.EventType.ERROR:
            device_time = before.payload.get("time")
        now = int(time.time())
        result = await mc.commands.set_time(now)
    except Exception as e:
        logger.error(f"❌ Не удалось выставить часы ноды: {e!r}")
        return

    fmt = '%Y.%m.%d %H:%M:%S'
    was = ""
    if device_time is not None:
        was = f", было {datetime.fromtimestamp(device_time).strftime(fmt)} ({device_time - now:+d} с)"
    if result is not None and result.type != events.EventType.ERROR:
        logger.info(f"🕐 Часы ноды выставлены по компьютеру: {datetime.fromtimestamp(now).strftime(fmt)}{was}")
    elif device_time is not None and device_time > now:
        logger.warning(
            f"⚠️  Часы ноды убежали вперёд{was} — прошивка назад их не переводит, "
            f"оставляю как есть"
        )
    else:
        logger.error(f"❌ Не удалось выставить часы ноды: {result.payload if result else 'нет ответа'}{was}")


async def run_bot(mc: MeshCore, port: str, config: dict,
                  advert_interval_minutes: int, advert_flood_interval_hours: int):
    """Одна сессия работы с устройством: от инициализации до обрыва связи.

    Бросает DeviceDisconnected, если COM-порт отвалился, — переподключением
    занимается main().
    """
    connection_lost = asyncio.Event()
    disconnect_reason: dict = {}

    def on_disconnected(event):
        disconnect_reason.update(event.payload or {})
        connection_lost.set()

    # Библиотека шлёт DISCONNECTED из connection_lost() последовательного порта
    # (выдернули USB, устройство перезагрузилось) и при ошибке записи в порт.
    mc.subscribe(events.EventType.DISCONNECTED, on_disconnected)

    # DEVICE_QUERY с версией 3 переключает прошивку на CHANNEL_MSG_RECV_V3 — только
    # в нём библиотека отдаёт txt_hash для точного поиска маршрута. Прошивка держит
    # эту версию в RAM до перезагрузки, поэтому объявлять её надо при каждом старте.
    device_info = await mc.commands.send_device_query()
    max_contacts = None
    if device_info is None or device_info.type == events.EventType.ERROR:
        logger.warning(f"⚠️  DEVICE_QUERY не удался ({device_info}) — поиск маршрута по msg_hash работать не будет")
    else:
        info = device_info.payload
        max_contacts = info.get("max_contacts")
        logger.info(
            f"📟 Устройство: {info.get('model', '?')}, прошивка {info.get('ver', '?')} "
            f"(сборка {info.get('fw_build', '?')}, протокол {info.get('fw ver', '?')})"
        )
    await sync_device_clock(mc)
    await mc.commands.set_flood_scope(None)
    mc.set_decrypt_channel_logs(True)

    # decrypt_channels в RX_LOG_DATA (msg_hash/pkt_hash для точного сопоставления
    # маршрута с сообщением) работает только для каналов, чей секрет библиотека
    # уже знает — а узнаёт она его только через ответ на get_channel().
    max_channel_idx = int(os.environ.get("MAX_CHANNEL_IDX", "10"))
    channel_names: dict[int, str] = {}
    for channel_idx in range(max_channel_idx + 1):
        try:
            event = await mc.commands.get_channel(channel_idx)
            channel_name = event.payload.get("channel_name", "") if event else ""
            if channel_name:
                channel_names[channel_idx] = channel_name
                logger.info(f"   ✅ Канал {channel_idx} получен: name='{channel_name}'")
            else:
                logger.info(f"   Канал {channel_idx} пуст, пропускаю")
        except Exception as e:
            logger.debug(f"   Канал {channel_idx} недоступен: {e}")
    resolve_tak_only_channels(config, channel_names)

    logger.info("=" * 50)
    logger.info(f"🎉 MeshCore Bot v{BOT_VERSION} запущен! "
                f"(версия задеплоена {deployed_at():%d.%m.%Y %H:%M})")
    logger.info(f"📡 Подключено к {port}")
    logger.info("=" * 50 + "\n")

    await ensure_auto_add_contacts(mc)
    subscribe_contact_events(mc, max_contacts, config["contacts_new_channel_idx"],
                             config["contacts_welcome_channel_idx"])
    # До запуска корутин: отправки любого модуля попадут в лог эха ретрансляторов.
    own_sends = track_own_sends(mc)

    await mc.ensure_contacts()
    mc.auto_update_contacts = True
    logger.info(f"📇 Контактов синхронизировано: {len(mc.contacts)} из {max_contacts or '?'}")
    for contact in mc.contacts.values():
        logger.info(f"   Контакт: {contact}")

    async def send_advert(flood: bool):
        kind = "широковещательный (flood)" if flood else "обычный"
        logger.info(f"📢 Отправляю {kind} advert...")
        try:
            result = await mc.commands.send_advert(flood=flood)
            logger.info(f"   ✅ Advert ({kind}) отправлен успешно: {result}")
        except Exception as e:
            logger.error(f"   ❌ Ошибка отправки advert ({kind}): {e}")

    async def announce_bot_version():
        """Сообщает версию бота в BOT_VER_CHANNEL — раз за процесс, а не при
        каждом переподключении к ноде: перезапуск бота, а не обрыв USB."""
        channel_idx = config["bot_ver_channel_idx"]
        if channel_idx is None or config.get("_bot_ver_announced"):
            return
        await asyncio.sleep(10.0)
        config["_bot_ver_announced"] = True
        text = to_lat(f"🤖 Бот запущен, версия {BOT_VERSION} от {deployed_at():%d.%m}")
        # С проверкой эха и одной переотправкой: по логам 25–27.10 у 5 из 9 запусков
        # нода отвечала OK, а ретранслятор пакет не услышал и в канал он не доходил.
        if await send_until_heard(mc, channel_idx, text, label="Версия бота",
                                  target=f"канал {channel_idx}"):
            logger.info(f"🤖 Версия бота {BOT_VERSION} отправлена в канал {channel_idx}: {text}")

    async def advert_scheduler():
        await asyncio.sleep(5.0)
        await send_advert(flood=True)

        interval_seconds = advert_interval_minutes * 60
        flood_every_n_ticks = max(
            1, round((advert_flood_interval_hours * 3600) / interval_seconds)
        )
        tick = 0
        while True:
            await asyncio.sleep(interval_seconds)
            tick += 1
            await send_advert(flood=(tick % flood_every_n_ticks == 0))

    async def message_poller():
        # Лог 2026-10-15/16: ~3.5% сообщений приходили на 15–75 с позже эфира —
        # пачкой вместе со следующим сообщением; за 30 с терялся и маршрут.
        # Пока выборка библиотеки идёт, не лезем: два get_msg разом путают ответы.
        while True:
            await asyncio.sleep(MESSAGE_POLL_INTERVAL_SECONDS)
            fetch_task = getattr(mc, "_auto_fetch_task", None)
            if fetch_task is not None and not fetch_task.done():
                continue
            try:
                fetched = 0
                while fetched < 50:
                    result = await mc.commands.get_msg()
                    if result is None or result.type in (
                        events.EventType.NO_MORE_MSGS, events.EventType.ERROR
                    ):
                        break
                    fetched += 1
                    await asyncio.sleep(0.1)
                if fetched:
                    logger.info(
                        f"📥 Страховочный опрос: с ноды забрано сообщений: {fetched} "
                        f"(push MESSAGES_WAITING не дошёл)"
                    )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"⚠️  Страховочный опрос сообщений: {e!r}")

    # Задачи обработки сообщений: хранятся, чтобы их не собрал GC и чтобы отменить
    # при обрыве сессии (иначе они продолжат работать со старым `mc`).
    message_tasks: set = set()

    async def listen():
        await mc.start_auto_message_fetching()
        logger.info("🤖 Бот готов! Ожидаю входящие сообщения...\n")

        processed_messages: set = set()
        # Ответы уходят в эфир по одному: сообщения обрабатываются параллельными
        # задачами, и без замка части ответов разных людей шли бы вперемешку без паузы.
        send_lock = asyncio.Lock()

        # Метка времени личного сообщения (`timestamp` в SEND_TXT_MSG) для каждого адресата
        # строго возрастает. Библиотека берёт целые секунды, и пустой ACK с мгновенным ответом
        # («так») уходили в одну секунду: получатель считает сообщение с не большей меткой, чем
        # у предыдущего, повтором и не показывает его.
        last_dm_timestamp: dict[str, int] = {}

        def next_dm_timestamp(dest: str) -> int:
            ts = max(int(time.time()), last_dm_timestamp.get(dest, 0) + 1)
            last_dm_timestamp[dest] = ts
            return ts
        # Только текстовые сообщения: иначе подбор по времени подхватывает путь
        # чужого (или собственного, услышанного эхом) ADVERT/ACK/PATH.
        PAYLOAD_TXT_MSG = 2
        PAYLOAD_GRP_TXT = 5
        route_cache: list = []
        route_by_hash: dict = {}

        def on_rx_log(event):
            if event.type != events.EventType.RX_LOG_DATA:
                return
            rx_log = event.payload

            # Отключено: сырой payload каждого RX_LOG забивал журнал.
            # if LOG_VERBOSE:
            #     logger.info(f"  ----- rx_log payload = {rx_log}")

            payload_type = rx_log.get('payload_type')

            # Ретрансляция собственной передачи бота: её логирует own_sends, а в
            # route_cache ей не место — иначе подбор по времени возьмёт её путь.
            if own_sends.match(rx_log) is not None:
                return

            recv_time = rx_log.get('recv_time')
            path = rx_log.get('path')
            path_len = rx_log.get('path_len')
            msg_hash = rx_log.get('msg_hash')
            current_time = int(datetime.now().timestamp())
            # Событие сообщения прошивка создаёт по первой услышанной копии, остальные —
            # эхо ретрансляторов. Поэтому храним первую копию и не перезаписываем её,
            # даже с пустым путём: пустой путь = услышано напрямую от отправителя.
            if msg_hash is not None and msg_hash not in route_by_hash:
                route_by_hash[msg_hash] = {
                    'path': path or '',
                    'path_len': path_len or 0,
                    'stored_at': current_time,
                }
                if LOG_VERBOSE:
                    logger.info(f"   🔍 RX_LOG сохранена по msg_hash={msg_hash}: path={path}, path_len={path_len}")
            elif msg_hash is not None and LOG_VERBOSE:
                logger.info(f"   🔍 RX_LOG эхо msg_hash={msg_hash} пропущено: path={path}, path_len={path_len}")
            if msg_hash is not None:
                for k in [k for k, v in route_by_hash.items() if current_time - v['stored_at'] > 30]:
                    del route_by_hash[k]
            if recv_time and path and payload_type in (PAYLOAD_TXT_MSG, PAYLOAD_GRP_TXT):
                pkt_payload = rx_log.get('pkt_payload') or b''
                is_dm = payload_type == PAYLOAD_TXT_MSG
                route_cache.append({
                    'recv_time': recv_time,
                    'payload_type': payload_type,
                    # TEXT_MSG начинается с однобайтовых хэшей получателя и отправителя —
                    # по ним отсеиваются чужие личные сообщения, услышанные в эфире.
                    'dst': pkt_payload[0:1].hex() if is_dm else None,
                    'src': pkt_payload[1:2].hex() if is_dm else None,
                    'path': path,
                    'path_len': path_len,
                })
                if LOG_VERBOSE:
                    logger.info(
                        f"   🔍 RX_LOG сохранена: recv_time={recv_time}, type={payload_type}, path={path}, path_len={path_len}"
                        + (f", {pkt_payload[1:2].hex()}→{pkt_payload[0:1].hex()}" if is_dm else "")
                    )
                route_cache[:] = [r for r in route_cache if current_time - r['recv_time'] <= 30]

        mc.subscribe(events.EventType.RX_LOG_DATA, on_rx_log)

        async def process_message(payload, is_channel=False, route_data=None):

            # Отключено: сырой payload каждого сообщения.
            # if LOG_VERBOSE:
            #     logger.info(f"  ----- payload = {payload}")
            sender = ""

            weather_channel_idx = config.get("weather_broadcast", {}).get("channel_idx", 3)
            if is_channel:
                channel_idx = payload.get('channel_idx', '?')
                #if channel_idx == weather_channel_idx:
                #    return
                full_text = payload.get('text', '').strip()
                sender_timestamp = payload.get('sender_timestamp', 0)
                path_len = payload.get('path_len', 0)
                if ':' in full_text:
                    parts = full_text.split(':', 1)
                    text = parts[1].strip()
                    sender = parts[0].strip()
                else:
                    text = full_text
                source_key = f"channel_{channel_idx}"
                source_name = f"канал {channel_idx}"
                dest_key = f"channel_{channel_idx}"
            else:
                source_key = payload.get('pubkey_prefix', '?')
                text = payload.get('text', '').strip()
                sender_timestamp = payload.get('sender_timestamp', 0)
                path_len = payload.get('path_len', 0)
                source_name = f"контакт {source_key[:12]}"
                dest_key = source_key

            msg_id = f"{source_key}:{sender_timestamp}:{text}"
            if msg_id in processed_messages:
                logger.debug(f"Дубликат от {source_name}, пропускаю")
                return
            processed_messages.add(msg_id)

            logger.info(f"📬 От {source_name}: '{text}'")

            # Канал «только так»: всё, кроме слова «так», игнорируется (и блэклист не проверяется).
            if is_channel and channel_idx in config.get("tak_only_idx", ()) and not is_tak(text):
                logger.debug(f"   Канал {channel_idx} — только «так», пропускаю: '{text}'")
                return

            # Блэклист: имя в канале — из текста «Имя: …», в личке — из контакта по ключу.
            # Отказ — только на команды: обычную болтовню бот и так не комментирует.
            blacklisted = False
            blacklist = config.get("blacklist")
            if is_command(text) and blacklist:
                if is_channel:
                    who = sender
                else:
                    contact = mc.get_contact_by_key_prefix(source_key)
                    who = (contact or {}).get("adv_name") or ""
                blacklisted = is_blacklisted(who, blacklist.patterns)
                if blacklisted:
                    logger.info(f"   🚫 «{who}» в блэклисте, команда не выполняется: '{text}'")

            if not is_channel and not blacklisted:
                try:
                    await mc.commands.send_msg(source_key, "",
                                               timestamp=next_dm_timestamp(source_key))
                    logger.info("   ✅ Подтверждение отправлено")
                except Exception as e:
                    logger.error(f"   ⚠️  Ошибка отправки ACK: {e}")

            hops = 0 if path_len == 255 else path_len
            if blacklisted:
                response_all = BLACKLIST_REPLY
            else:
                response_all = await dispatch(
                    text,
                    hops=hops,
                    route_data=route_data,
                    weather_api_key=config["openweathermap_api_key"],
                    config=config,
                    mc=mc,
                    sender_key="" if is_channel else source_key,
                    sender_name=sender if is_channel else "",
                )

            if response_all is not None:
                response_all = to_lat(response_all)

                addressee = "" if is_unaddressed(text) else sender
                responses = split_msg(response_all, addressee, 130 if is_channel else 150)

                async with send_lock:
                    for response in responses:
                        try:
                            logger.info(f"   📤 Отправляю ответ... {response}")
                            if is_channel:
                                channel_idx = payload.get('channel_idx', 0)
                                sent = await mc.commands.send_chan_msg(channel_idx, response)
                            else:
                                sent = await mc.commands.send_msg(dest_key, response,
                                                                  timestamp=next_dm_timestamp(dest_key))
                            if sent is not None and sent.type == events.EventType.ERROR:
                                logger.error(f"   ❌ Нода отклонила ответ: {sent.payload}")
                            else:
                                logger.info("   ✨ Ответ успешно отправлен!")
                        except Exception as e:
                            logger.error(f"   ❌ Ошибка отправки ответа: {e}")
                        # Пауза не блокирует цикл событий, но держит замок — следующий
                        # ответ уйдёт не раньше чем через 2 с.
                        await asyncio.sleep(2.0)

        async def handle_message(payload, is_channel, route_data):
            try:
                await process_message(payload, is_channel=is_channel, route_data=route_data)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"Ошибка обработки события: {e}")
                traceback.print_exc()

        while True:
            contact_event = asyncio.create_task(
                mc.wait_for_event(events.EventType.CONTACT_MSG_RECV, timeout=60)
            )
            channel_event = asyncio.create_task(
                mc.wait_for_event(events.EventType.CHANNEL_MSG_RECV, timeout=60)
            )

            done, pending = await asyncio.wait(
                [contact_event, channel_event],
                return_when=asyncio.FIRST_COMPLETED
            )

            for task in pending:
                task.cancel()

            for task in done:
                try:
                    event = task.result()
                    if event:
                        is_channel = event.type == events.EventType.CHANNEL_MSG_RECV
                        logger.info(f"   is_channel = {is_channel}   event.type = {event.type}")
                        event_time = time.time()
                        sender_timestamp = event.payload.get('sender_timestamp')
                        txt_hash = event.payload.get('txt_hash')
                        route_data = None
                        if txt_hash is not None:
                            # RX_LOG (с точным msg_hash) обычно приходит чуть позже самого
                            # сообщения — недолго подождём его, прежде чем откатываться
                            # на менее точный подбор по времени.
                            for _ in range(10):
                                if txt_hash in route_by_hash:
                                    route_data = route_by_hash[txt_hash]
                                    logger.info(f"   🔍 Маршрут найден точно по msg_hash={txt_hash}: path={route_data['path']}")
                                    break
                                await asyncio.sleep(0.2)
                        if route_data is None and sender_timestamp:
                            if is_channel:
                                candidates = [r for r in route_cache if r['payload_type'] == PAYLOAD_GRP_TXT]
                            else:
                                src = (event.payload.get('pubkey_prefix') or '')[:2]
                                dst = (mc.self_info.get('public_key') or '')[:2]
                                candidates = [
                                    r for r in route_cache
                                    if r['payload_type'] == PAYLOAD_TXT_MSG and r['src'] == src and r['dst'] == dst
                                ]
                            # 1) По времени прихода: RX_LOG того же пакета приходит за ~15 мс до
                            # события, recv_time — по часам компьютера. Не зависит ни от часов
                            # отправителя, ни от повторов лички (sender_timestamp — время создания
                            # сообщения, при повторной отправке он отстаёт на десятки секунд).
                            ev_path_len = event.payload.get('path_len')
                            fresh = [
                                r for r in candidates
                                if -1 <= event_time - r['recv_time'] <= 3 and r['path_len'] == ev_path_len
                            ]
                            best = max(fresh, key=lambda r: r['recv_time'], default=None)
                            if best is not None:
                                route_data = {'path': best['path'], 'path_len': best['path_len']}
                                logger.info(
                                    f"   🔍 Маршрут найден: по приходу, recv_time={best['recv_time']}, "
                                    f"до события {event_time - best['recv_time']:.1f}s"
                                )
                            # 2) Запасной — по sender_timestamp, как раньше.
                            if route_data is None:
                                best = min(candidates, key=lambda r: abs(sender_timestamp - r['recv_time']), default=None)
                                if best is not None and abs(sender_timestamp - best['recv_time']) <= 7:
                                    route_data = {'path': best['path'], 'path_len': best['path_len']}
                                    logger.info(
                                        f"   🔍 Маршрут найден: по sender_ts={sender_timestamp}, recv_time={best['recv_time']}, "
                                        f"diff={abs(sender_timestamp - best['recv_time'])}s"
                                    )
                            if route_data is None:
                                logger.info(
                                    f"   🔍 Маршрут не найден для sender_ts={sender_timestamp}, "
                                    f"доступно recv_times: {[r['recv_time'] for r in candidates]}"
                                )
                        # Отдельной задачей: медленная команда (сетевой таймаут до 15 с)
                        # не должна задерживать приём и обработку следующих сообщений.
                        task = asyncio.create_task(handle_message(event.payload, is_channel, route_data))
                        message_tasks.add(task)
                        task.add_done_callback(message_tasks.discard)
                except asyncio.CancelledError:
                    pass
                except Exception as e:
                    logger.error(f"Ошибка обработки события: {e}")
                    traceback.print_exc()

    workers = asyncio.gather(
        listen(),
        message_poller(),
        weather_broadcast_scheduler(mc, config),
        traffic_broadcast_scheduler(mc, config),
        versions_broadcast_scheduler(mc, config),
        uvb76_broadcast_scheduler(mc, config),
        contacts_cleanup_scheduler(mc, config),
        telemetry_scheduler(mc, config),
        announce_bot_version(),
        advert_scheduler(),
    )
    lost_wait = asyncio.create_task(connection_lost.wait())
    try:
        await asyncio.wait({workers, lost_wait}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        # И при обрыве связи, и при Ctrl+C: все корутины держат старый `mc`,
        # после переподключения их запускает заново уже новая сессия.
        lost_wait.cancel()
        workers.cancel()
        for task in list(message_tasks):
            task.cancel()
        try:
            await workers
        except asyncio.CancelledError:
            pass
        except Exception as e:
            if not (connection_lost.is_set() or not mc.is_connected):
                logger.error(f"Ошибка в listen(): {e!r}")
                traceback.print_exc()

    if connection_lost.is_set() or not mc.is_connected:
        raise DeviceDisconnected(disconnect_reason.get("reason", "unknown"))


async def main():
    port, config, advert_interval_minutes, advert_flood_interval_hours = load_settings()
    reconnect_attempts = config["reconnect"]["attempts"]
    reconnect_delay_seconds = config["reconnect"]["delay_seconds"]

    failed_attempts = 0
    while True:
        try:
            mc = await open_device(port)
        except Exception as e:
            failed_attempts += 1
            logger.error(
                f"❌ Не удалось подключиться к {port}: {e!r} "
                f"(попытка {failed_attempts}/{reconnect_attempts})"
            )
            if failed_attempts >= reconnect_attempts:
                logger.error("=" * 50)
                logger.error(
                    f"🛑 Устройство на {port} недоступно после {reconnect_attempts} попыток — бот остановлен"
                )
                logger.error("=" * 50)
                sys.exit(1)
            logger.info(f"⏳ Следующая попытка подключения через {reconnect_delay_seconds} с")
            await asyncio.sleep(reconnect_delay_seconds)
            continue

        if failed_attempts:
            logger.info(f"✅ Переподключение к {port} удалось с попытки {failed_attempts + 1}")
        failed_attempts = 0

        try:
            await run_bot(mc, port, config, advert_interval_minutes, advert_flood_interval_hours)
            return
        except DeviceDisconnected as e:
            logger.error("=" * 50)
            logger.error(
                f"🔌 Связь с устройством на {port} потеряна (причина: {e}) — "
                f"перезапуск через {reconnect_delay_seconds} с, "
                f"до {reconnect_attempts} попыток"
            )
            logger.error("=" * 50)
        except asyncio.CancelledError:
            logger.info("\n" + "=" * 50)
            logger.info("🛑 Бот остановлен пользователем")
            logger.info("=" * 50)
            raise
        finally:
            await close_device(mc)

        await asyncio.sleep(reconnect_delay_seconds)


#test_split()
if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
