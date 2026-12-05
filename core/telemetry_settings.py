"""Настройки опроса телеметрии, которые правятся с веб-страницы: список нод и интервал.

Хранятся в таблице `setting` базы телеметрии (`TELEMETRY_DB`); пишет их веб-сервис
(`core/telemetry_web.py`), читает бот (`core/telemetry.py`) — раз в несколько секунд,
так что перезапуск не нужен. Пока в базе ничего не сохранено, действуют значения из
`.env` (`TELEMETRY_NODES`, `TELEMETRY_INTERVAL`); сохранённое в базе приоритетнее.

Модуль не зависит ни от `meshcore`, ни от `aiohttp` — его импортируют оба процесса.
"""

import json
import sqlite3
import time

# Чаще не опрашиваем: каждый опрос — несколько пакетов в общем эфире.
MIN_INTERVAL_SECONDS = 10 * 60
MAX_INTERVAL_SECONDS = 7 * 86400
MAX_NODES = 20
MAX_NAME_LENGTH = 64

_TABLE = """
CREATE TABLE IF NOT EXISTS setting (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    updated_at  INTEGER NOT NULL
);
"""


class SettingsError(ValueError):
    """Введённое значение не принято; текст — для показа человеку."""


def ensure_table(db: sqlite3.Connection) -> None:
    db.execute(_TABLE)


def parse_interval(raw) -> int | None:
    """`30m`/`1h`/`2d` -> секунды (число без суффикса — часы); нечитаемое — None."""
    text = str(raw if raw is not None else "").strip().lower()
    units = {"m": 60, "h": 3600, "d": 86400}
    try:
        if text and text[-1] in units:
            return int(text[:-1]) * units[text[-1]]
        return int(text) * 3600
    except ValueError:
        return None


def split_names(raw: str) -> list[str]:
    """`A, B,,C` -> [A, B, C] (как TELEMETRY_NODES в .env)."""
    return [part.strip() for part in (raw or "").split(",") if part.strip()]


def check_nodes(names) -> list[str]:
    """Проверяет список имён нод; возвращает его без пустых и повторов (порядок сохраняется)."""
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise SettingsError("нужен список имён нод")
    result: list[str] = []
    for name in names:
        name = name.strip()
        if not name:
            continue
        if len(name) > MAX_NAME_LENGTH:
            raise SettingsError(f"имя ноды длиннее {MAX_NAME_LENGTH} символов: «{name[:20]}…»")
        if "," in name or any(ord(ch) < 32 for ch in name):
            raise SettingsError(f"в имени ноды нельзя запятую и управляющие символы: «{name}»")
        if name.casefold() not in (r.casefold() for r in result):
            result.append(name)
    if len(result) > MAX_NODES:
        raise SettingsError(f"нод не больше {MAX_NODES}")
    return result


def check_interval(seconds) -> int:
    """0 — опрос выключен; иначе от 10 минут до 7 суток."""
    if isinstance(seconds, bool) or not isinstance(seconds, int):
        raise SettingsError("интервал — целое число секунд")
    if seconds == 0:
        return 0
    if not MIN_INTERVAL_SECONDS <= seconds <= MAX_INTERVAL_SECONDS:
        raise SettingsError(f"интервал: 0 (выключить) или от {MIN_INTERVAL_SECONDS // 60} минут "
                            f"до {MAX_INTERVAL_SECONDS // 86400} суток")
    return seconds


def read_stored(db: sqlite3.Connection) -> dict:
    """Что сохранено в базе: {'nodes': [...], 'interval_s': int, 'updated_at': int} — только заданное."""
    stored: dict = {}
    try:
        rows = db.execute("SELECT key, value, updated_at FROM setting").fetchall()
    except sqlite3.OperationalError:       # таблицы ещё нет — бот не успел создать базу
        return stored
    for key, value, updated_at in rows:
        try:
            if key == "nodes":
                stored["nodes"] = check_nodes(json.loads(value))
            elif key == "interval_s":
                stored["interval_s"] = check_interval(json.loads(value))
        except (ValueError, TypeError):    # испорченное значение — как будто его нет
            continue
        stored["updated_at"] = max(stored.get("updated_at", 0), updated_at)
    return stored


def effective(db: sqlite3.Connection, env_nodes: list[str], env_interval: int) -> dict:
    """Действующие настройки: из базы, а чего там нет — из .env. `source` — откуда каждая."""
    stored = read_stored(db)
    return {
        "nodes": stored["nodes"] if "nodes" in stored else list(env_nodes),
        "interval_s": stored["interval_s"] if "interval_s" in stored else env_interval,
        "nodes_source": "db" if "nodes" in stored else "env",
        "interval_source": "db" if "interval_s" in stored else "env",
        "updated_at": stored.get("updated_at"),
    }


def save(db: sqlite3.Connection, nodes: list[str], interval_s: int) -> None:
    """Сохраняет обе настройки (значения уже проверены `check_*`). Коммит — на вызывающем."""
    now = int(time.time())
    for key, value in (("nodes", nodes), ("interval_s", interval_s)):
        db.execute("INSERT INTO setting (key, value, updated_at) VALUES (?,?,?) "
                   "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                   (key, json.dumps(value, ensure_ascii=False), now))
