"""Настройки опроса телеметрии, которые правятся с веб-страницы: список нод и интервал.

Хранятся в таблице `setting` базы телеметрии (`TELEMETRY_DB`); пишет их веб-сервис
(`core/telemetry_web.py`), читает бот (`core/telemetry.py`) — раз в несколько секунд,
так что перезапуск не нужен. Пока в базе ничего не сохранено, действуют значения из
`.env` (`TELEMETRY_NODES`, `TELEMETRY_INTERVAL`); сохранённое в базе приоритетнее.

Там же — очередь принудительных опросов (`poll_request`): кнопка «Опросить сейчас» на
странице кладёт запрос, бот забирает его тем же способом и ставит ноду первой в очередь.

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
# Принудительный опрос одной ноды — не чаще раза в столько секунд (считая и плановые опросы этой ноды).
FORCE_MIN_GAP_SECONDS = 180

_TABLE = """
CREATE TABLE IF NOT EXISTS setting (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    updated_at  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS poll_request (
    node_id       INTEGER PRIMARY KEY,
    requested_at  INTEGER NOT NULL,
    taken_at      INTEGER
);
"""


class SettingsError(ValueError):
    """Введённое значение не принято; текст — для показа человеку."""


class PollRequestError(Exception):
    """Принудительный опрос не принят. `status` — HTTP-код, `retry_after` — через сколько секунд можно снова."""

    def __init__(self, message: str, status: int = 409, retry_after: int = 0):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def ensure_table(db: sqlite3.Connection) -> None:
    db.executescript(_TABLE)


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


def force_state(db: sqlite3.Connection, node_id: int) -> dict:
    """Состояние принудительного опроса ноды: `pending` — запрос ждёт бота, `available_at` — с какого
    момента можно просить снова (последний опрос или запрос + `FORCE_MIN_GAP_SECONDS`; None — сразу)."""
    try:
        req = db.execute("SELECT requested_at, taken_at FROM poll_request WHERE node_id = ?", (node_id,)).fetchone()
    except sqlite3.OperationalError:       # таблицы ещё нет — бот не перезапущен после обновления
        req = None
    last_poll = db.execute("SELECT MAX(ts) FROM poll WHERE node_id = ?", (node_id,)).fetchone()[0]
    last = max(req[0] if req else 0, last_poll or 0)
    return {"pending": bool(req and req[1] is None),
            "available_at": last + FORCE_MIN_GAP_SECONDS if last else None}


def request_poll(db: sqlite3.Connection, node_id: int, now: int | None = None) -> int:
    """Просит бота опросить ноду вне расписания. Возвращает время, с которого можно просить снова.

    Не принимает запрос (`PollRequestError`), если нода неизвестна или выключена, прошлый запрос ещё
    не выполнен или с последнего опроса/запроса прошло меньше `FORCE_MIN_GAP_SECONDS`. Проверка и запись —
    одной транзакцией, чтобы две вкладки не прошли одновременно. Коммит — на вызывающем.
    """
    now = int(time.time()) if now is None else now
    db.execute("BEGIN IMMEDIATE")
    row = db.execute("SELECT enabled FROM node WHERE id = ?", (node_id,)).fetchone()
    if row is None or not row[0]:
        raise PollRequestError("такой ноды нет в списке опроса", status=404)
    state = force_state(db, node_id)
    if state["pending"]:
        raise PollRequestError("запрос уже принят — нода ждёт очереди на опрос")
    if state["available_at"] and now < state["available_at"]:
        wait = state["available_at"] - now
        raise PollRequestError(f"не чаще раза в {FORCE_MIN_GAP_SECONDS // 60} минуты: подождите ещё {wait} с",
                               status=429, retry_after=wait)
    db.execute("INSERT INTO poll_request (node_id, requested_at, taken_at) VALUES (?,?,NULL) "
               "ON CONFLICT(node_id) DO UPDATE SET requested_at = excluded.requested_at, taken_at = NULL",
               (node_id, now))
    return now + FORCE_MIN_GAP_SECONDS


def take_requests(db: sqlite3.Connection) -> list[tuple[int, int]]:
    """Бот забирает невыполненные запросы: [(node_id, requested_at)], отмечая их взятыми."""
    try:
        rows = db.execute("SELECT node_id, requested_at FROM poll_request WHERE taken_at IS NULL").fetchall()
    except sqlite3.OperationalError:
        return []
    if rows:
        with db:       # отмечаем ровно прочитанные запросы: пришедший между чтением и записью останется на следующий раз
            db.executemany("UPDATE poll_request SET taken_at = ? WHERE node_id = ? AND requested_at = ? AND taken_at IS NULL",
                           [(int(time.time()), r[0], r[1]) for r in rows])
    return [(r[0], r[1]) for r in rows]
