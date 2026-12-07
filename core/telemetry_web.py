"""Веб-страница с телеметрией нод: читает базу, которую пишет core/telemetry.py.

Отдельный процесс (`python telemetry_web.py`), не часть бота: падение страницы не
трогает бота, и наоборот. Данные читает только на чтение (`query_only`); пишет в базу
единственное — настройки опроса (список нод и интервал, таблица `setting`), которые
бот подхватывает сам. Без авторизации — адрес для прослушивания задаёт
`TELEMETRY_WEB_HOST`, на сервере это должен быть адрес в локальной сети; правка
настроек поэтому защищена только от запросов с чужих страниц (JSON и проверка Origin).

  GET  /                 страница (web/telemetry.html)
  GET  /api/data?range=  24h | 7d | 30d | 90d — сводка по всем нодам, статистика и ряды за период, события
  GET  /api/settings     список нод (с отметкой, нашёл ли их бот в контактах) и интервал опроса
  POST /api/settings     {"nodes": [имена], "interval_s": секунды (0 — выключить)}
  POST /api/poll         {"node_id": id} — опросить ноду вне расписания (не чаще раза в 3 минуты на ноду)
"""

import asyncio
import logging
import math
import os
import sqlite3
import time
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import web

from core import telemetry_settings

logger = logging.getLogger(__name__)

_HTML = Path(__file__).resolve().parent.parent / "web" / "telemetry.html"
RANGES = {"24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400, "90d": 90 * 86400}
# Рядов длиннее недели укрупняем в корзины, чтобы на график уходило ~300–400 точек.
_RAW_MAX_SECONDS = 7 * 86400
_TARGET_POINTS = 400
GAUGES = ["batt_v", "temp_c", "noise_floor", "last_snr"]
_SPARK_SECONDS = 7 * 86400
_EVENTS_LIMIT = 40

_STATS_SQL = """
SELECT MIN(value) AS vmin, MAX(value) AS vmax, AVG(value) AS vavg, COUNT(*) AS n,
       (SELECT ts FROM reading WHERE node_id=:n AND metric=:m AND ts>=:since ORDER BY value ASC,  ts DESC LIMIT 1) AS ts_min,
       (SELECT ts FROM reading WHERE node_id=:n AND metric=:m AND ts>=:since ORDER BY value DESC, ts DESC LIMIT 1) AS ts_max
FROM reading WHERE node_id=:n AND metric=:m AND ts>=:since"""

# Пакетов в час из счётчика: разность соседних значений; сброс при перезагрузке (разность < 0) пропускается.
_RATE_SQL = """
WITH d AS (
  SELECT ts, value,
         value - LAG(value) OVER (ORDER BY ts) AS dv,
         ts    - LAG(ts)    OVER (ORDER BY ts) AS dt
  FROM reading WHERE node_id = :n AND metric = :m AND ts >= :since - 86400)
SELECT ts, dv * 3600.0 / dt AS pph FROM d WHERE dv >= 0 AND dt > 0 AND ts >= :since ORDER BY ts"""


def load_env() -> dict:
    """Значения по умолчанию из .env: `nodes` (TELEMETRY_NODES), `interval_s` (TELEMETRY_INTERVAL),
    `min_gap_s` (TELEMETRY_MIN_GAP_SECONDS). Нечитаемый интервал — час, как у бота."""
    interval = telemetry_settings.parse_interval(os.environ.get("TELEMETRY_INTERVAL", "1h"))
    if interval is None:
        interval = 3600
    if 0 < interval < telemetry_settings.MIN_INTERVAL_SECONDS:
        interval = telemetry_settings.MIN_INTERVAL_SECONDS
    try:
        min_gap = max(0.0, float(os.environ.get("TELEMETRY_MIN_GAP_SECONDS", "120")))
    except ValueError:
        min_gap = 120.0
    return {"nodes": telemetry_settings.split_names(os.environ.get("TELEMETRY_NODES", "")),
            "interval_s": interval, "min_gap_s": min_gap}


def _series(db: sqlite3.Connection, node_id: int, metric: str, since: int, bucket: int) -> list[list]:
    """[[ts, среднее, мин, макс], ...]; без корзин мин и макс равны значению."""
    if bucket:
        rows = db.execute("SELECT ts / :b * :b, AVG(value), MIN(value), MAX(value) FROM reading "
                          "WHERE node_id = :n AND metric = :m AND ts >= :s GROUP BY ts / :b ORDER BY 1",
                          {"b": bucket, "n": node_id, "m": metric, "s": since}).fetchall()
    else:
        rows = db.execute("SELECT ts, value, value, value FROM reading WHERE node_id = ? AND metric = ? AND ts >= ? "
                          "ORDER BY ts", (node_id, metric, since)).fetchall()
    return [[r[0], round(r[1], 3), round(r[2], 3), round(r[3], 3)] for r in rows]


def _rate_series(rates: list, bucket: int) -> list[list]:
    if not bucket:
        return [[ts, round(v), round(v), round(v)] for ts, v in rates]
    groups: dict[int, list[float]] = {}
    for ts, v in rates:
        groups.setdefault(ts // bucket * bucket, []).append(v)
    return [[b, round(sum(v) / len(v)), round(min(v)), round(max(v))] for b, v in sorted(groups.items())]


def _status(age: float | None, interval: int) -> str:
    if age is None:
        return "new"
    if age <= 1.5 * interval + 300:
        return "ok"
    return "stale" if age <= 3 * interval + 300 else "down"


def build_payload(db_path: str, range_key: str, env: dict, tz: int) -> dict:
    """`env` — значения из .env, действующие, пока в базе нет сохранённых настроек (см. `load_env`)."""
    now = int(time.time())
    out = {"generated_at": now, "tz": tz, "interval_s": env["interval_s"], "range": range_key,
           "nodes": [], "events": []}
    if not os.path.exists(db_path):
        return out
    seconds = RANGES[range_key]
    since = now - seconds
    bucket = 0 if seconds <= _RAW_MAX_SECONDS else math.ceil(seconds / _TARGET_POINTS / 3600) * 3600
    out["bucket_s"] = bucket

    db = sqlite3.connect(db_path)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only = ON")
    try:
        # Интервал — действующий (мог быть изменён со страницы); 0 — опрос выключен, статусы тогда по часу.
        out["interval_s"] = telemetry_settings.effective(db, env["nodes"], env["interval_s"])["interval_s"]
        interval = out["interval_s"] or 3600
        # Файл базы мог создать сам веб-сервис (сохранил настройки до первого запуска бота) — таблиц данных ещё нет.
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'node'").fetchone():
            return out
        for n in db.execute("SELECT * FROM node WHERE enabled = 1 ORDER BY id").fetchall():
            nid = n["id"]
            last_ok = db.execute("SELECT MAX(ts) FROM poll WHERE node_id = ? AND ok = 1", (nid,)).fetchone()[0]
            p = db.execute("SELECT COUNT(*) AS n, SUM(ok) AS ok, AVG(rtt_ms) AS rtt FROM poll WHERE node_id = ? AND ts > ?",
                           (nid, now - 7 * 86400)).fetchone()
            last_poll = db.execute("SELECT path_hex, path_len, ok, error FROM poll WHERE node_id = ? ORDER BY ts DESC LIMIT 1",
                                   (nid,)).fetchone()
            latest, latest_ts = {}, {}
            for r in db.execute(
                    "SELECT metric, value, ts FROM reading r WHERE node_id = ? AND ts = "
                    "(SELECT MAX(ts) FROM reading WHERE node_id = r.node_id AND metric = r.metric)", (nid,)):
                latest[r["metric"]] = r["value"]
                latest_ts[r["metric"]] = r["ts"]
            force = telemetry_settings.force_state(db, nid)
            node = {
                "id": nid, "name": n["name"], "role": n["role"],
                "force_pending": force["pending"], "force_at": force["available_at"],
                "path": last_poll["path_hex"] if last_poll else None,
                "hops": last_poll["path_len"] if last_poll else None,
                "last_error": last_poll["error"] if last_poll and not last_poll["ok"] else None,
                "last_ok": last_ok,
                "status": _status(now - last_ok if last_ok else None, interval),
                "polls7d": p["n"], "success7d": round(p["ok"] * 100 / p["n"], 1) if p["n"] else None,
                "rtt_ms": round(p["rtt"]) if p["rtt"] else None,
                "latest": latest, "latest_ts": latest_ts, "stats": {}, "series": {},
                "spark": _series(db, nid, "batt_v", now - _SPARK_SECONDS, 0),
            }
            for m in GAUGES:
                s = db.execute(_STATS_SQL, {"n": nid, "m": m, "since": since}).fetchone()
                if s["n"]:
                    node["stats"][m] = {k: (round(s[k], 3) if isinstance(s[k], float) else s[k]) for k in s.keys()}
                node["series"][m] = _series(db, nid, m, since, bucket)
            rates = [(r["ts"], r["pph"]) for r in db.execute(_RATE_SQL, {"n": nid, "m": "nb_recv", "since": since})]
            node["series"]["rx_pph"] = _rate_series(rates, bucket)
            if rates:
                vals = [v for _, v in rates]
                node["stats"]["rx_pph"] = {"vmin": round(min(vals)), "vmax": round(max(vals)),
                                           "vavg": round(sum(vals) / len(vals)), "n": len(vals)}
            node["polls"] = [dict(r) for r in db.execute(
                "SELECT ts, ok, rtt_ms, attempts, error FROM poll WHERE node_id = ? ORDER BY ts DESC LIMIT 8", (nid,))]
            out["nodes"].append(node)
        out["events"] = [dict(r) for r in db.execute(
            "SELECT e.ts, n.name AS node, e.kind, e.detail FROM event e JOIN node n ON n.id = e.node_id "
            "ORDER BY e.ts DESC, e.id DESC LIMIT ?", (_EVENTS_LIMIT,))]
    finally:
        db.close()
    return out


def get_settings(db_path: str, env: dict) -> dict:
    """Действующие настройки опроса и состояние каждой ноды списка.

    `state` ноды: `found` — бот нашёл её в контактах, `not_found` — в контактах такого имени нет
    (опрос будет заканчиваться ошибкой — проверьте написание, включая значки), `pending` —
    бот список ещё не применил (не запущен или не успел).
    """
    db = sqlite3.connect(db_path)
    db.execute("PRAGMA query_only = ON")
    try:
        s = telemetry_settings.effective(db, env["nodes"], env["interval_s"])
        known = {}
        try:
            known = {name: (enabled, pubkey) for name, enabled, pubkey in
                     db.execute("SELECT name, enabled, pubkey FROM node")}
        except sqlite3.OperationalError:
            pass
    finally:
        db.close()
    nodes = []
    for name in s["nodes"]:
        row = known.get(name)
        state = "pending" if row is None or not row[0] else ("found" if row[1] else "not_found")
        nodes.append({"name": name, "state": state})
    return {"nodes": nodes, "interval_s": s["interval_s"], "nodes_source": s["nodes_source"],
            "interval_source": s["interval_source"], "updated_at": s["updated_at"],
            "min_interval_s": telemetry_settings.MIN_INTERVAL_SECONDS,
            "max_interval_s": telemetry_settings.MAX_INTERVAL_SECONDS,
            "max_nodes": telemetry_settings.MAX_NODES, "min_gap_s": env["min_gap_s"]}


def put_settings(db_path: str, nodes: list[str], interval_s: int) -> None:
    """Сохраняет настройки (значения уже проверены). Единственная запись веб-сервиса в базу."""
    db = sqlite3.connect(db_path, timeout=10)
    try:
        telemetry_settings.ensure_table(db)
        telemetry_settings.save(db, nodes, interval_s)
        db.commit()
    finally:
        db.close()


def post_poll_request(db_path: str, node_id: int) -> int:
    """Кладёт запрос внепланового опроса ноды; возвращает, с какого момента можно просить снова.
    Не принят — `PollRequestError` (нет ноды, уже ждёт очереди, слишком часто)."""
    db = sqlite3.connect(db_path, timeout=10)
    try:
        telemetry_settings.ensure_table(db)
        try:
            available_at = telemetry_settings.request_poll(db, node_id)
        except telemetry_settings.PollRequestError:
            db.rollback()
            raise
        db.commit()
        return available_at
    finally:
        db.close()


def _allowed(request: web.Request) -> bool:
    """Менять что-либо можно только JSON-запросом со своей же страницы: авторизации нет, и без
    этой проверки любая открытая в браузере чужая страница могла бы менять настройки и дёргать опрос
    (JSON с другого сайта браузер без разрешения сервера не отправит, а Origin чужого хоста не пустим)."""
    origin = request.headers.get("Origin")
    return request.content_type == "application/json" and (origin is None or urlsplit(origin).netloc == request.host)


def make_app(db_path: str, env: dict, tz: int) -> web.Application:
    async def index(request: web.Request) -> web.StreamResponse:
        return web.FileResponse(_HTML, headers={"Cache-Control": "no-cache"})

    async def api_data(request: web.Request) -> web.Response:
        range_key = request.query.get("range", "7d")
        if range_key not in RANGES:
            return web.json_response({"error": f"range: одно из {', '.join(RANGES)}"}, status=400)
        try:
            payload = await asyncio.to_thread(build_payload, db_path, range_key, env, tz)
        except sqlite3.Error as e:
            logger.error(f"❌ База телеметрии: {e!r}")
            return web.json_response({"error": "база недоступна"}, status=503)
        return web.json_response(payload, headers={"Cache-Control": "no-store"})

    async def settings_payload() -> dict:
        if not os.path.exists(db_path):     # бот ещё не создал базу — показываем значения из .env
            return {"nodes": [{"name": n, "state": "pending"} for n in env["nodes"]],
                    "interval_s": env["interval_s"], "nodes_source": "env", "interval_source": "env",
                    "updated_at": None, "min_interval_s": telemetry_settings.MIN_INTERVAL_SECONDS,
                    "max_interval_s": telemetry_settings.MAX_INTERVAL_SECONDS,
                    "max_nodes": telemetry_settings.MAX_NODES, "min_gap_s": env["min_gap_s"]}
        return await asyncio.to_thread(get_settings, db_path, env)

    async def api_settings_get(request: web.Request) -> web.Response:
        try:
            return web.json_response(await settings_payload(), headers={"Cache-Control": "no-store"})
        except sqlite3.Error as e:
            logger.error(f"❌ База телеметрии: {e!r}")
            return web.json_response({"error": "база недоступна"}, status=503)

    async def api_settings_post(request: web.Request) -> web.Response:
        if not _allowed(request):
            return web.json_response({"error": "запрос не принят"}, status=403)
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise telemetry_settings.SettingsError("ожидается объект {nodes, interval_s}")
            nodes = telemetry_settings.check_nodes(body.get("nodes"))
            interval_s = telemetry_settings.check_interval(body.get("interval_s"))
        except telemetry_settings.SettingsError as e:
            return web.json_response({"error": str(e)}, status=400)
        except ValueError:
            return web.json_response({"error": "тело запроса — не JSON"}, status=400)
        try:
            await asyncio.to_thread(put_settings, db_path, nodes, interval_s)
        except sqlite3.Error as e:
            logger.error(f"❌ Не сохранить настройки телеметрии: {e!r}")
            return web.json_response({"error": "база недоступна"}, status=503)
        logger.info(f"⚙️  Настройки телеметрии сохранены с {request.remote}: ноды {nodes}, "
                    f"интервал {interval_s} с (бот применит в течение ~15 с)")
        return web.json_response(await settings_payload(), headers={"Cache-Control": "no-store"})

    async def api_poll_post(request: web.Request) -> web.Response:
        if not _allowed(request):
            return web.json_response({"error": "запрос не принят"}, status=403)
        try:
            body = await request.json()
            node_id = body.get("node_id") if isinstance(body, dict) else None
            if isinstance(node_id, bool) or not isinstance(node_id, int):
                return web.json_response({"error": "нужен node_id — число"}, status=400)
        except ValueError:
            return web.json_response({"error": "тело запроса — не JSON"}, status=400)
        if not os.path.exists(db_path):
            return web.json_response({"error": "база ещё не создана — бот не запускался"}, status=409)
        try:
            available_at = await asyncio.to_thread(post_poll_request, db_path, node_id)
        except telemetry_settings.PollRequestError as e:
            headers = {"Retry-After": str(e.retry_after)} if e.retry_after else {}
            return web.json_response({"error": str(e), "retry_after": e.retry_after}, status=e.status, headers=headers)
        except sqlite3.Error as e:
            logger.error(f"❌ Не записать запрос опроса: {e!r}")
            return web.json_response({"error": "база недоступна"}, status=503)
        logger.info(f"📈 Запрос внепланового опроса ноды {node_id} с {request.remote}")
        return web.json_response({"ok": True, "available_at": available_at}, headers={"Cache-Control": "no-store"})

    app = web.Application()
    app.router.add_post("/api/poll", api_poll_post)
    app.router.add_get("/", index)
    app.router.add_get("/api/data", api_data)
    app.router.add_get("/api/settings", api_settings_get)
    app.router.add_post("/api/settings", api_settings_post)
    return app
