"""Опрос телеметрии своих нод и запись в SQLite (`TELEMETRY_DB`).

Каждые `TELEMETRY_INTERVAL` (по умолчанию час) бот просит у каждой ноды из
`TELEMETRY_NODES` два ответа: статус (радио-счётчики, шум, аптайм, батарея) и
телеметрию LPP (напряжение, температура). Запросы идут по маршруту, который
уже сохранён в контакте на ноде бота, — своих маршрутов модуль не ведёт.

Чтобы не забивать эфир, опрос идёт строго по одной ноде: у каждой своё время
следующего опроса (интервал ±10 %, фазы у нод со временем расходятся), а между
началами опросов разных нод выдерживается пауза `TELEMETRY_MIN_GAP_SECONDS`.
Не ответила — до `TELEMETRY_RETRIES` повторов с паузой
`TELEMETRY_RETRY_DELAY_SECONDS`. Ответила только половина (статус или телеметрия) —
недостающая добирается одним повторным запросом через ту же паузу, и опрос
записывается удачным; в логе и в `poll.error` — причина, по которой части нет. Время следующего опроса берётся из базы, так
что перезапуск бота не вызывает внеочередного опроса всех нод разом.

Читает базу отдельный веб-сервис (`telemetry_web.py`, `core/telemetry_web.py`). Он же
меняет список нод и интервал (таблица `setting`, `core/telemetry_settings.py`): бот
перечитывает их каждые `_SETTINGS_CHECK_SECONDS`, а `TELEMETRY_NODES`/`TELEMETRY_INTERVAL`
из `.env` действуют, пока в базе ничего не сохранено.
"""

import asyncio
import contextlib
import logging
import random
import sqlite3
import time

from meshcore.events import EventType
from meshcore.packets import BinaryReqType

from core import telemetry_settings

logger = logging.getLogger(__name__)

# Как часто планировщик заглядывает в таблицу `setting`: правка с веб-страницы применяется не позже.
_SETTINGS_CHECK_SECONDS = 15.0
# «Времени следующего опроса нет» (опрос по расписанию выключен): ждём только принудительных запросов.
_NEVER = float("inf")

# Разброс интервала между опросами одной ноды: ±10 %.
_JITTER = 0.10
# Первый опрос ноды, которой в базе ещё нет, — не раньше чем через столько секунд после старта.
_FIRST_POLL_DELAY_SECONDS = 30.0
# Сколько ждать ответа ноды на один запрос, секунд (минимум; библиотека берёт
# больше, если нода сама предложила большее время).
_RESPONSE_TIMEOUT_SECONDS = 10
# Соседние запросы к одной ноде (статус, затем телеметрия) — с паузой.
_BETWEEN_REQUESTS_SECONDS = 2.0
# После опроса — столько секунд ждём, пока прошивка пришлёт PATH_UPDATE и библиотека обновит
# контакт: путь пишется в базу уже после ответа (ответ, пришедший flood'ом, меняет маршрут).
_PATH_SETTLE_SECONDS = 1.5
# Последний путь, который мы видели у контакта (ключ — public_key hex): для строки лога о PATH_UPDATE.
_last_path: dict[str, tuple[int | None, str | None]] = {}
# Нода, которую опрашивают прямо сейчас (None — опроса нет): по логу видно, пришёл ли PATH_UPDATE
# во время опроса или сам по себе (чужой трафик, приложение на той же ноде).
_polling_now: str | None = None
# Вместо пути в `poll.path_hex` у опроса собственной ноды бота: веб-страница по нему пишет «это сама нода бота»
# (радиомаршрута у неё нет, а «пути нет, flood» вводил бы в заблуждение).
_SELF_PATH_MARK = "self"
# Тип контакта companion в протоколе MeshCore (у репитера 2, у room server 3, у сенсора 4).
_COMPANION_TYPE = 1
# Сколько подряд неудачных опросов считается «нода пропала».
_OFFLINE_AFTER_FAILED_POLLS = 2

_SCHEMA = """
CREATE TABLE IF NOT EXISTS node (
    id               INTEGER PRIMARY KEY,
    name             TEXT    NOT NULL UNIQUE,
    pubkey           TEXT    UNIQUE,
    role             TEXT,
    enabled          INTEGER NOT NULL DEFAULT 1,
    added_at         INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS metric (
    key     TEXT PRIMARY KEY,
    title   TEXT NOT NULL,
    unit    TEXT NOT NULL,
    kind    TEXT NOT NULL CHECK (kind IN ('gauge', 'counter')),
    source  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS poll (
    node_id   INTEGER NOT NULL REFERENCES node(id),
    ts        INTEGER NOT NULL,
    ok        INTEGER NOT NULL,
    rtt_ms    INTEGER,
    attempts  INTEGER NOT NULL DEFAULT 1,
    path_len  INTEGER,
    path_hex  TEXT,
    error     TEXT,
    PRIMARY KEY (node_id, ts)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS reading (
    node_id  INTEGER NOT NULL REFERENCES node(id),
    metric   TEXT    NOT NULL REFERENCES metric(key),
    ts       INTEGER NOT NULL,
    value    REAL    NOT NULL,
    PRIMARY KEY (node_id, metric, ts)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS event (
    id       INTEGER PRIMARY KEY,
    node_id  INTEGER NOT NULL REFERENCES node(id),
    ts       INTEGER NOT NULL,
    kind     TEXT    NOT NULL,
    detail   TEXT
);
CREATE INDEX IF NOT EXISTS event_ts ON event (ts DESC);
"""

# (ключ, название, единица, gauge/counter, источник)
_KNOWN_METRICS = [
    ("batt_v", "Напряжение батареи", "V", "gauge", "telemetry"),
    ("temp_c", "Температура", "°C", "gauge", "telemetry"),
    ("noise_floor", "Шум эфира", "dBm", "gauge", "status"),
    ("last_snr", "SNR последнего пакета", "dB", "gauge", "status"),
    ("last_rssi", "RSSI последнего пакета", "dBm", "gauge", "status"),
    ("tx_queue_len", "Очередь передачи", "шт", "gauge", "status"),
    ("uptime_s", "Аптайм", "с", "counter", "status"),
    ("nb_recv", "Принято пакетов", "шт", "counter", "status"),
    ("nb_sent", "Отправлено пакетов", "шт", "counter", "status"),
    ("recv_errors", "Ошибки приёма", "шт", "counter", "status"),
    ("airtime_s", "Эфирное время передачи", "с", "counter", "status"),
    ("rx_airtime_s", "Эфирное время приёма", "с", "counter", "status"),
    ("sent_flood", "Передано flood", "шт", "counter", "status"),
    ("sent_direct", "Передано direct", "шт", "counter", "status"),
    ("recv_flood", "Принято flood", "шт", "counter", "status"),
    ("recv_direct", "Принято direct", "шт", "counter", "status"),
    ("flood_dups", "Дубли flood", "шт", "counter", "status"),
    ("direct_dups", "Дубли direct", "шт", "counter", "status"),
    ("full_evts", "Переполнений очереди", "шт", "counter", "status"),
]
# Значение шума эфира, которое означает сбой измерения, а не реальный уровень.
_BAD_NOISE_FLOOR = -120.0
# Поля ответа статуса, которые называются в базе иначе.
_STATUS_RENAMES = {"airtime": "airtime_s", "uptime": "uptime_s", "rx_airtime": "rx_airtime_s"}


def open_db(path: str) -> sqlite3.Connection:
    """Открывает базу (создаёт таблицы, если их нет). Писатель — только бот."""
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode = WAL")      # веб-сервис читает, пока бот пишет
    db.execute("PRAGMA synchronous = NORMAL")
    db.executescript(_SCHEMA)
    telemetry_settings.ensure_table(db)
    db.executemany("INSERT OR IGNORE INTO metric (key, title, unit, kind, source) VALUES (?,?,?,?,?)",
                   _KNOWN_METRICS)
    db.commit()
    return db


def _ensure_metric(db: sqlite3.Connection, key: str, source: str) -> None:
    """Незнакомая метрика (другая прошивка, другой датчик) заводится на лету."""
    db.execute("INSERT OR IGNORE INTO metric (key, title, unit, kind, source) VALUES (?,?,?,?,?)",
               (key, key, "", "gauge", source))


def _is_self(mc, name: str) -> bool:
    """Имя в списке — это сама нода бота (подключённая к боту по USB/TCP)."""
    own = (getattr(mc, "self_info", None) or {}).get("name")
    return bool(own) and own == name


async def _poll_self_readings(mc) -> tuple[dict[str, float], str | None]:
    """Показания собственной ноды бота: локальные команды (радиоэфир не нужен).

    Возвращает ({метрика: значение}, причина, если не получили ничего). Имена метрик —
    те же, что у статуса удалённых нод; `batt_v` — из телеметрии (датчик), напряжение из
    статистики (мВ) — запасное `batt_v_status`.
    """
    readings: dict[str, float] = {}
    problems: list[str] = []

    async def ask(label: str, call, mapping: dict[str, str]) -> None:
        try:
            event = await call()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            problems.append(f"{label}: {e!r}")
            return
        if event is None or event.type == EventType.ERROR:
            problems.append(f"{label}: {None if event is None else event.payload}")
            return
        for src, dst in mapping.items():
            value = event.payload.get(src)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                readings[dst] = float(value)

    # Статистику ноды запрашиваем теми же командами, что показывает приложение (CMD_GET_STATS).
    await ask("статистика ядра", mc.commands.get_stats_core,
              {"battery_mv": "batt_mv", "uptime_secs": "uptime_s", "queue_len": "tx_queue_len"})
    await ask("статистика радио", mc.commands.get_stats_radio,
              {"noise_floor": "noise_floor", "last_rssi": "last_rssi", "last_snr": "last_snr",
               "tx_air_secs": "airtime_s", "rx_air_secs": "rx_airtime_s"})
    await ask("статистика пакетов", mc.commands.get_stats_packets,
              {"recv": "nb_recv", "sent": "nb_sent", "flood_tx": "sent_flood", "direct_tx": "sent_direct",
               "flood_rx": "recv_flood", "direct_rx": "recv_direct", "recv_errors": "recv_errors"})
    if "batt_mv" in readings:
        readings["batt_v_status"] = readings.pop("batt_mv") / 1000.0

    try:
        event = await mc.commands.get_self_telemetry()
        if event is not None and event.type != EventType.ERROR:
            readings.update(_lpp_readings(event.payload.get("lpp")))
        else:
            problems.append(f"телеметрия: {None if event is None else event.payload}")
    except asyncio.CancelledError:
        raise
    except Exception as e:
        problems.append(f"телеметрия: {e!r}")

    if readings:
        return readings, None
    return {}, "; ".join(problems) or "пустой ответ"


async def _poll_self(mc, db: sqlite3.Connection, node: dict, cfg: dict) -> bool:
    """Опрос собственной ноды бота: без эфира, без повторов и без пути."""
    readings, error = await _poll_self_readings(mc)
    ts = int(time.time())
    if not readings:
        logger.warning(f"📡 Телеметрия {node['name']} (нода бота): нет данных — {error}")
        store_poll(db, node, ts, None, None, 1, None, _SELF_PATH_MARK, error, cfg["low_battery_v"])
        return False
    store_poll(db, node, ts, readings, None, 1, None, _SELF_PATH_MARK, None, cfg["low_battery_v"])
    logger.info(f"📡 Телеметрия {node['name']} (нода бота): {len(readings)} показаний, "
                f"{readings.get('batt_v', readings.get('batt_v_status', float('nan'))):.2f} В")
    return True


def sync_nodes(db: sqlite3.Connection, mc, names: list[str]) -> list[dict]:
    """Приводит таблицу `node` в соответствие с `TELEMETRY_NODES`.

    Нода ищется в контактах бота по имени; ключ запоминается, чтобы переименование
    не разрывало историю. Имя самой ноды бота (`mc.self_info["name"]`) допустимо:
    она опрашивается локально, а не по радио. Нет в контактах — строка всё равно заводится (опрос
    такой ноды закончится ошибкой «нет в контактах»). Убранные из env выключаются,
    история остаётся.
    """
    now = int(time.time())
    result = []
    for name in names:
        if _is_self(mc, name):
            # Нода самого бота в своих контактах не числится: ключ и тип берём из SELF_INFO.
            pubkey = mc.self_info.get("public_key")
            role = {1: "companion", 2: "repeater", 3: "room", 4: "sensor"}.get(mc.self_info.get("adv_type")) or "companion"
        else:
            contact = mc.get_contact_by_name(name)
            pubkey = contact["public_key"] if contact else None
            role = {1: "companion", 2: "repeater", 3: "room", 4: "sensor"}.get(contact.get("type")) if contact else None
        row = db.execute("SELECT id FROM node WHERE name = ?", (name,)).fetchone()
        if row is None and pubkey:
            # Переименованная нода: тот же ключ — та же строка.
            row = db.execute("SELECT id FROM node WHERE pubkey = ?", (pubkey,)).fetchone()
        if row is None:
            cur = db.execute("INSERT INTO node (name, pubkey, role, enabled, added_at) VALUES (?,?,?,1,?)",
                             (name, pubkey, role, now))
            node_id = cur.lastrowid
        else:
            node_id = row[0]
            db.execute("UPDATE node SET name = ?, pubkey = COALESCE(?, pubkey), role = COALESCE(?, role), enabled = 1 WHERE id = ?",
                       (name, pubkey, role, node_id))
        result.append({"id": node_id, "name": name})
    if result:
        placeholders = ",".join("?" * len(result))
        db.execute(f"UPDATE node SET enabled = 0 WHERE id NOT IN ({placeholders})", [n["id"] for n in result])
    else:       # `NOT IN (NULL)` не истинно ни для одной строки — пустой список обрабатываем отдельно
        db.execute("UPDATE node SET enabled = 0")
    db.commit()
    return result


def _lpp_readings(lpp) -> dict[str, float]:
    """Ответ телеметрии (список {channel, type, value}) -> {метрика: значение}.

    Канал 1 — собственные датчики ноды: voltage -> batt_v, temperature -> temp_c.
    Остальное (внешние датчики) — под именем `<тип>_<канал>`.
    """
    out: dict[str, float] = {}
    for item in lpp or []:
        value = item.get("value")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        kind, channel = item.get("type"), item.get("channel")
        if channel == 1 and kind == "voltage":
            key = "batt_v"
        elif channel == 1 and kind == "temperature":
            key = "temp_c"
        else:
            key = f"{kind}_{channel}"
        out[key] = float(value)
    return out


def _status_readings(status: dict) -> dict[str, float]:
    out: dict[str, float] = {}
    for field, value in status.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if field == "bat":                       # мВ; свою телеметрию пишем в вольтах
            out["batt_v_status"] = value / 1000.0
            continue
        out[_STATUS_RENAMES.get(field, field)] = float(value)
    return out


def _fmt_duration(seconds: float) -> str:
    seconds = int(seconds)
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    if days:
        return f"{days} д {hours} ч"
    return f"{hours} ч {rest // 60} мин"


def store_poll(db: sqlite3.Connection, node: dict, ts: int, readings: dict[str, float] | None,
               rtt_ms: int | None, attempts: int, path_len: int | None, path_hex: str | None,
               error: str | None, low_battery_v: float) -> None:
    """Записывает результат опроса и события (перезагрузка, пропала/вернулась, низкий заряд)."""
    ok = readings is not None
    node_id = node["id"]
    prev_polls = db.execute("SELECT ok, ts FROM poll WHERE node_id = ? ORDER BY ts DESC LIMIT ?",
                            (node_id, _OFFLINE_AFTER_FAILED_POLLS - 1)).fetchall()
    last_event = db.execute("SELECT kind FROM event WHERE node_id = ? ORDER BY ts DESC, id DESC LIMIT 1",
                            (node_id,)).fetchone()
    events: list[tuple[str, str]] = []

    if ok:
        # Шум ровно −120 dBm — ошибка измерения (нода отдаёт заглушку), в базу не пишем.
        if readings.get("noise_floor") == _BAD_NOISE_FLOOR:
            del readings["noise_floor"]
            logger.warning(f"⚠️  Телеметрия {node['name']}: шум эфира {_BAD_NOISE_FLOOR:.0f} dBm — ошибка измерения, не записан")

        # Батарея: свой датчик точнее, статус — запасной источник (то же напряжение в мВ).
        if "batt_v" not in readings and "batt_v_status" in readings:
            readings["batt_v"] = readings["batt_v_status"]
        readings.pop("batt_v_status", None)

        prev_uptime = db.execute("SELECT value FROM reading WHERE node_id = ? AND metric = 'uptime_s' "
                                 "ORDER BY ts DESC LIMIT 1", (node_id,)).fetchone()
        uptime = readings.get("uptime_s")
        if prev_uptime and uptime is not None and uptime < prev_uptime[0]:
            events.append(("reboot", f"аптайм сброшен, было {_fmt_duration(prev_uptime[0])}"))

        if last_event and last_event[0] == "offline":
            last_ok = db.execute("SELECT MAX(ts) FROM poll WHERE node_id = ? AND ok = 1", (node_id,)).fetchone()[0]
            silent = f", молчала {_fmt_duration(ts - last_ok)}" if last_ok else ""
            events.append(("online", f"ответила{silent}"))

        batt = readings.get("batt_v")
        if low_battery_v > 0 and batt is not None and batt < low_battery_v:
            prev_batt = db.execute("SELECT value FROM reading WHERE node_id = ? AND metric = 'batt_v' "
                                   "ORDER BY ts DESC LIMIT 1", (node_id,)).fetchone()
            if prev_batt is None or prev_batt[0] >= low_battery_v:
                events.append(("low_battery", f"{batt:.2f} В, порог {low_battery_v:.2f} В"))
    else:
        # Этот опрос неудачный; «пропала» — если до него подряд уже были неудачные
        # и о пропаже ещё не сообщалось.
        needed = _OFFLINE_AFTER_FAILED_POLLS - 1
        if (len(prev_polls) == needed and all(not p[0] for p in prev_polls)
                and not (last_event and last_event[0] == "offline")):
            events.append(("offline", f"нет ответа на {_OFFLINE_AFTER_FAILED_POLLS} опроса подряд"))

    with db:
        db.execute("INSERT OR REPLACE INTO poll (node_id, ts, ok, rtt_ms, attempts, path_len, path_hex, error) "
                   "VALUES (?,?,?,?,?,?,?,?)", (node_id, ts, int(ok), rtt_ms, attempts, path_len, path_hex, error))
        for key, value in (readings or {}).items():
            _ensure_metric(db, key, "other")
            db.execute("INSERT OR REPLACE INTO reading (node_id, metric, ts, value) VALUES (?,?,?,?)",
                       (node_id, key, ts, value))
        for kind, detail in events:
            db.execute("INSERT INTO event (node_id, ts, kind, detail) VALUES (?,?,?,?)", (node_id, ts, kind, detail))
    for kind, detail in events:
        logger.info(f"🔔 Телеметрия {node['name']}: {kind} — {detail}")


def _contact_path(contact: dict) -> tuple[int | None, str | None]:
    """Сохранённый на ноде маршрут до контакта: (число хопов, hex) или (None, None), если пути нет (flood)."""
    path_len = contact.get("out_path_len")
    if path_len is None or path_len < 0 or path_len == 255:
        return None, None
    return path_len, contact.get("out_path") or ""


_by_key_warned = False


async def _read_node_contact(mc, node_name: str, contact: dict) -> dict | None:
    """Свежий контакт прямо с ноды бота (команда 30, GET_CONTACT_BY_KEY): USB через мультиплексор,
    в радиоэфир не уходит.

    Кеш библиотеки меняется только по PATH_UPDATE/advert от ноды; путь, который поменяли из
    приложения на той же ноде (сброс, «Напрямую»), до бота не доходит — страница показывала
    устаревший. Запрос возвращает один контакт, а не весь список. Не получилось (прошивка не
    знает команду, ошибка, таймаут) — None, вызывающий берёт кеш; предупреждение — один раз.
    """
    global _by_key_warned
    try:
        res = await mc.commands.get_contact_by_key(bytes.fromhex(contact["public_key"]))
        payload = res.payload
        if res.type == EventType.ERROR or not isinstance(payload, dict) or "out_path_len" not in payload:
            raise RuntimeError(f"ответ {res.type}: {payload}")
    except asyncio.CancelledError:
        raise
    except Exception as e:
        if not _by_key_warned:
            _by_key_warned = True
            logger.warning(f"📡 Телеметрия {node_name}: контакт с ноды (команда 30) не получен: {e!r} — "
                           f"беру кеш; дальше такие ошибки только в debug")
        else:
            logger.debug(f"📡 Телеметрия {node_name}: контакт с ноды не получен: {e!r}")
        return None
    cached = mc.get_contact_by_name(node_name)
    if cached is not None:
        cached.update(payload)   # библиотека сама кеш по этому ответу не обновляет
    return payload


async def _path_after(mc, node_name: str, contact: dict, before: tuple[int | None, str | None]
                      ) -> tuple[int | None, str | None]:
    """Маршрут до ноды после опроса, а не до него.

    Нода сама перестраивает сохранённый путь по ответам (ответ, пришедший flood'ом, даёт новый
    путь, а при неудаче с прямым маршрутом он сбрасывается), и приложение, сидящее на той же ноде,
    меняет его тоже. Контакт в кеше библиотеки обновляется на месте по событию PATH_UPDATE
    (`_contact_change` → `ensure_contacts`), поэтому после короткой паузы читаем его заново.
    Изменение за время опроса пишется в лог.
    """
    await asyncio.sleep(_PATH_SETTLE_SECONDS)
    fresh = await _read_node_contact(mc, node_name, contact) or mc.get_contact_by_name(node_name) or contact
    after = _contact_path(fresh)
    if fresh.get("public_key"):
        _last_path[fresh["public_key"]] = after
    if after != before:
        logger.info(f"📡 Телеметрия {node_name}: маршрут изменился за время опроса: "
                    f"{_path_text(before)} → {_path_text(after)}")
    return after


def _path_text(path: tuple[int | None, str | None]) -> str:
    path_len, path_hex = path
    return f"{path_len} хоп., {path_hex}" if path_len is not None else "пути нет (flood)"


def watch_path_updates(mc):
    """Подписка на PATH_UPDATE и ADVERTISEMENT: путь контакта на ноде бота — строкой в лог.

    События несут только public_key, поэтому свежий контакт читается с ноды (команда 30) под
    замком запросов — не вклинивается в идущий опрос. В строке: старый и новый путь, и пришло ли
    событие во время опроса (какой ноды) или вне его. Старый путь известен, только если мы уже
    видели контакт (после опроса или прошлого события), иначе «?». PATH_UPDATE пишется для любых
    контактов. ADVERTISEMENT — только для нод, которые уже опрашивались (иначе на каждый advert
    из эфира ушёл бы запрос к ноде), и каждый раз, даже если путь не изменился («путь не
    изменился: …»): так видно, меняет ли advert путь. Возвращает список подписок.
    """
    async def on_path_update(event) -> None:
        await handle(event, "PATH_UPDATE", tracked_only=False)

    async def on_advertisement(event) -> None:
        await handle(event, "ADVERTISEMENT", tracked_only=True)

    async def handle(event, label: str, tracked_only: bool) -> None:
        key = (event.payload or {}).get("public_key")
        if not key or (tracked_only and key not in _last_path):
            return
        contact = mc.get_contact_by_key_prefix(key)
        name = (contact or {}).get("adv_name") or key[:12]
        during = f"во время опроса {_polling_now}" if _polling_now else "вне опроса"
        lock = getattr(mc.commands, "_mesh_request_lock", None) or contextlib.nullcontext()
        try:
            async with lock:
                fresh = await _read_node_contact(mc, name, contact) if contact else None
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.debug(f"🧭 {label} {name}: не прочитать контакт: {e!r}")
            fresh = None
        source = fresh or contact
        if source is None:
            logger.info(f"🧭 {label} {name}: контакта нет в кеше, {during}")
            return
        new = _contact_path(source)
        old = _last_path.get(key)
        known = key in _last_path
        _last_path[key] = new
        if known and old == new:
            change = f"путь не изменился: {_path_text(new)}"
        else:
            change = f"{_path_text(old) if known else '?'} → {_path_text(new)}"
        stale = "" if fresh else " (с ноды не прочитан, по кешу)"
        logger.info(f"🧭 {label} {name}: {change}, {during}{stale}")

    return [mc.subscribe(EventType.PATH_UPDATE, on_path_update),
            mc.subscribe(EventType.ADVERTISEMENT, on_advertisement)]


async def _fetch(mc, contact: dict, what: str) -> tuple[dict | list | None, str | None, int | None]:
    """Один запрос к ноде: `what` — "status" или "telemetry".

    Возвращает (ответ, причина неудачи, время ответа в мс). Библиотечные
    `req_*_sync` при любой неудаче отдают просто None, поэтому запрос собран
    здесь сам, по их образцу: так в логе видно, отказала ли нода сразу (на саму
    команду пришёл ERROR) или команда ушла, а ответ не пришёл.
    """
    if what == "status":
        kind, response = BinaryReqType.STATUS, EventType.STATUS_RESPONSE
    else:
        kind, response = BinaryReqType.TELEMETRY, EventType.TELEMETRY_RESPONSE
    # Тот же замок, что у `req_*_sync` библиотеки: запросы к нодам идут по одному.
    lock = getattr(mc.commands, "_mesh_request_lock", None) or contextlib.nullcontext()
    started = time.monotonic()
    try:
        async with lock:
            sent = await mc.commands.send_binary_req(contact, kind, min_timeout=_RESPONSE_TIMEOUT_SECONDS)
            if sent.type == EventType.ERROR:
                # no_event_received — библиотека не дождалась от НАШЕЙ ноды подтверждения
                # команды (MSG_SENT); остальное — ответ ноды ERROR (отказ).
                reason = sent.payload.get("reason") if isinstance(sent.payload, dict) else None
                if reason == "no_event_received":
                    return None, "нода бота не подтвердила команду (нет MSG_SENT)", None
                return None, f"нода бота отклонила команду: {sent.payload}", None
            timeout = max(sent.payload.get("suggested_timeout", 0) / 800, _RESPONSE_TIMEOUT_SECONDS)
            event = await mc.dispatcher.wait_for_event(
                response, attribute_filters={"tag": sent.payload["expected_ack"].hex()}, timeout=timeout)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        return None, f"ошибка: {e!r}", None
    if event is None:
        return None, f"ответ не пришёл за {timeout:g} с", None
    payload = event.payload["lpp"] if what == "telemetry" else event.payload
    if not payload:
        return None, "пустой ответ", None
    return payload, None, int((time.monotonic() - started) * 1000)


async def poll_node(mc, db: sqlite3.Connection, node: dict, cfg: dict) -> bool:
    """Опрашивает одну ноду с повторами. True — хоть что-то ответило."""
    if _is_self(mc, node["name"]):
        return await _poll_self(mc, db, node, cfg)
    contact = mc.get_contact_by_name(node["name"])
    if contact is None:
        logger.warning(f"📡 Телеметрия {node['name']}: нет в контактах бота — пропускаю")
        store_poll(db, node, int(time.time()), None, None, 0, None, None, "нет в контактах",
                   cfg["low_battery_v"])
        return False

    path_before = _contact_path(contact)
    path_text = _path_text(path_before)
    name, delay = node["name"], cfg["retry_delay_seconds"]
    attempts = 1 + cfg["retries"]
    error = "нет ответа"
    # Companion-нода статус удалённо не отдаёт (шум, аптайм, счётчики), только телеметрию:
    # запрос статуса каждый раз уходил в эфир впустую и стоил ~25 с ожидания и повтора.
    with_status = contact.get("type") != _COMPANION_TYPE
    for attempt in range(1, attempts + 1):
        if with_status:
            status, why_status, rtt_status = await _fetch(mc, contact, "status")
            await asyncio.sleep(_BETWEEN_REQUESTS_SECONDS)
        else:
            status, why_status, rtt_status = None, None, None
        lpp, why_lpp, rtt_lpp = await _fetch(mc, contact, "telemetry")
        rtt = rtt_status or rtt_lpp
        if status or lpp:
            note = None
            if with_status and not (status and lpp):
                # Ответила только половина: добираем недостающую одним запросом, а не
                # повторяем весь опрос — нода, не умеющая что-то одно, не должна
                # получать лишние запросы каждый раз.
                what, missing, why = (("status", "статус", why_status) if not status
                                      else ("telemetry", "телеметрия", why_lpp))
                logger.warning(f"📡 Телеметрия {name}: нет части «{missing}» ({why}, путь {path_text}); "
                               f"добираю её один раз через {delay:g} с")
                await asyncio.sleep(delay)
                extra, why_extra, rtt_extra = await _fetch(mc, contact, what)
                if extra:
                    status, lpp = (extra, lpp) if what == "status" else (status, extra)
                    rtt = rtt or rtt_extra
                else:
                    note = f"нет части «{missing}»: {why_extra}"
                    logger.warning(f"📡 Телеметрия {name}: и после повтора нет части «{missing}» ({why_extra})")
            readings = {**_status_readings(status or {}), **_lpp_readings(lpp)}
            ts = int(time.time())
            path_len, path_hex = await _path_after(mc, name, contact, path_before)
            store_poll(db, node, ts, readings, rtt, attempt, path_len, path_hex, note,
                       cfg["low_battery_v"])
            got = ("статус" if status else "") + (" + " if status and lpp else "") + ("телеметрия" if lpp else "")
            logger.info(f"📡 Телеметрия {name}: {got}, попытка {attempt}/{attempts}, путь {_path_text((path_len, path_hex))}, "
                        f"{readings.get('batt_v', float('nan')):.2f} В, "
                        f"{readings.get('temp_c', float('nan')):.1f} °C")
            return True
        error = f"статус: {why_status}; телеметрия: {why_lpp}" if with_status else f"телеметрия: {why_lpp}"
        if attempt < attempts:
            logger.warning(f"📡 Телеметрия {name}: нет ответа (попытка {attempt}/{attempts}, путь {path_text}) — "
                           f"{error}; повтор через {delay:g} с")
            await asyncio.sleep(delay)
    logger.warning(f"📡 Телеметрия {name}: нет ответа после {attempts} попыток — {error}")
    ts = int(time.time())
    path_len, path_hex = await _path_after(mc, name, contact, path_before)
    store_poll(db, node, ts, None, None, attempts, path_len, path_hex, error, cfg["low_battery_v"])
    return False


def _initial_due(db: sqlite3.Connection, node: dict, interval: float, now: float) -> float:
    """Когда опрашивать ноду в первый раз после старта: по последнему опросу из базы."""
    row = db.execute("SELECT MAX(ts) FROM poll WHERE node_id = ?", (node["id"],)).fetchone()
    last = row[0] if row else None
    if last is None:
        return now + _FIRST_POLL_DELAY_SECONDS + random.uniform(0, 10)
    return last + interval * random.uniform(1 - _JITTER, 1 + _JITTER)


def _interval_text(seconds: float) -> str:
    if seconds % 3600 == 0:
        return f"{seconds / 3600:g} ч"
    return f"{seconds / 60:g} мин"


def _apply_settings(db: sqlite3.Connection, mc, cfg: dict, settings: dict, old_due: dict,
                    old_interval: int | None) -> tuple[list[dict], dict]:
    """Приводит базу и расписание к действующим настройкам; возвращает (ноды, время следующего опроса).

    Ноды, остававшиеся в списке, сохраняют своё время опроса (если интервал не менялся);
    новым и всем при смене интервала время считается заново — по последнему опросу из базы,
    так что правка не вызывает опроса всех нод разом (между опросами всё равно пауза min_gap).
    """
    names, interval = settings["nodes"], settings["interval_s"]
    nodes = sync_nodes(db, mc, names)
    if not names or interval <= 0:
        logger.info(f"📈 Опрос телеметрии отключён: {'нод нет' if not names else 'интервал 0'} "
                    f"(настройки — {'базы' if settings['nodes_source'] == 'db' or settings['interval_source'] == 'db' else '.env'})"
                    f"{'; принудительный опрос со страницы работает' if names else ''}")
        return nodes, {n["id"]: _NEVER for n in nodes}
    logger.info(f"📈 Опрос телеметрии: {', '.join(names)}; раз в {_interval_text(interval)} ±{_JITTER:.0%}, "
                f"до {cfg['retries']} повторов с паузой {cfg['retry_delay_seconds']:g} с, "
                f"пауза между нодами не меньше {cfg['min_gap_seconds']:g} с; база {cfg['db_path']}; "
                f"список нод — из {'базы (веб)' if settings['nodes_source'] == 'db' else '.env'}, "
                f"интервал — из {'базы (веб)' if settings['interval_source'] == 'db' else '.env'}")
    now = time.time()
    keep = old_interval == interval
    due = {n["id"]: (old_due[n["id"]] if keep and n["id"] in old_due else _initial_due(db, n, interval, now))
           for n in nodes}
    return nodes, due


def _apply_poll_requests(db: sqlite3.Connection, nodes: list[dict], due: dict) -> None:
    """Запросы «Опросить сейчас» со страницы: нода встаёт первой в очередь (пауза между нодами сохраняется).

    Запрос, на который уже ответил плановый опрос (он завершился позже запроса), пропускается.
    """
    try:
        requests = telemetry_settings.take_requests(db)
        by_id = {n["id"]: n for n in nodes}
        for node_id, requested_at in requests:
            node = by_id.get(node_id)
            if node is None:
                continue
            last = db.execute("SELECT MAX(ts) FROM poll WHERE node_id = ?", (node_id,)).fetchone()[0]
            if last and last >= requested_at:
                logger.info(f"📈 Запрос опроса {node['name']} со страницы пропущен: она уже опрошена после запроса")
                continue
            due[node_id] = 0.0
            logger.info(f"📈 Принудительный опрос {node['name']} (запрошен со страницы)")
    except sqlite3.Error as e:
        logger.warning(f"⚠️  Не прочитать запросы опроса из базы: {e!r}")


async def telemetry_scheduler(mc, config: dict) -> None:
    """Опрашивает ноды по расписанию; список нод и интервал — из базы (правятся с веб-страницы), иначе из .env.

    Настройки перечитываются каждые `_SETTINGS_CHECK_SECONDS`, поэтому планировщик работает
    всегда — и когда опрос выключен: его можно включить с веб-страницы без перезапуска.
    """
    global _polling_now
    cfg = config["telemetry"]
    db = open_db(cfg["db_path"])
    path_subscriptions = watch_path_updates(mc)
    try:
        applied: tuple | None = None
        nodes: list[dict] = []
        due: dict[int, float] = {}
        interval = 0
        last_end = 0.0
        while True:
            try:
                settings = telemetry_settings.effective(db, cfg["nodes"], cfg["interval_seconds"])
            except sqlite3.Error as e:
                logger.warning(f"⚠️  Не прочитать настройки телеметрии из базы: {e!r} — оставляю прежние")
                settings = None
            if settings is not None and (tuple(settings["nodes"]), settings["interval_s"]) != applied:
                if applied is not None:
                    logger.info("📈 Настройки телеметрии изменены — применяю")
                nodes, due = _apply_settings(db, mc, cfg, settings, due, interval if applied else None)
                interval = settings["interval_s"]
                applied = (tuple(settings["nodes"]), interval)
            if not nodes:
                await asyncio.sleep(_SETTINGS_CHECK_SECONDS)
                continue
            _apply_poll_requests(db, nodes, due)
            node = min(nodes, key=lambda n: due[n["id"]])
            wait = max(due[node["id"]] - time.time(), last_end + cfg["min_gap_seconds"] - time.time(), 0.0)
            if wait > 0:
                # Ждём не дольше периода проверки настроек и пересчитываем: нода могла пропасть из списка.
                await asyncio.sleep(min(wait, _SETTINGS_CHECK_SECONDS))
                continue
            _polling_now = node["name"]
            try:
                await poll_node(mc, db, node, cfg)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"❌ Ошибка опроса телеметрии {node['name']}: {e!r}")
            finally:
                _polling_now = None
            last_end = time.time()
            due[node["id"]] = (last_end + interval * random.uniform(1 - _JITTER, 1 + _JITTER)
                               if interval > 0 else _NEVER)
    finally:
        for subscription in path_subscriptions:
            mc.unsubscribe(subscription)
        db.close()
