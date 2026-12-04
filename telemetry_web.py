"""Запуск веб-страницы с телеметрией нод: `python telemetry_web.py`.

Читает базу `TELEMETRY_DB`, которую пишет бот (core/telemetry.py), и показывает её на
http://TELEMETRY_WEB_HOST:TELEMETRY_WEB_PORT/. Авторизации нет — слушать только адрес
в локальной сети. Устройство описано в core/telemetry_web.py.
"""

import logging
import os

from aiohttp import web
from dotenv import load_dotenv

from core.telemetry_web import make_app, parse_interval

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format='[%(asctime)s.%(msecs)03d] - %(message)s',
    datefmt='%Y.%m.%d %H:%M:%S',
    handlers=[logging.StreamHandler()],
    force=True,
)
logger = logging.getLogger(__name__)


def main() -> None:
    db_path = os.environ.get("TELEMETRY_DB", "telemetry.db").strip() or "telemetry.db"
    if not os.path.isabs(db_path):
        db_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), db_path)
    host = os.environ.get("TELEMETRY_WEB_HOST", "127.0.0.1").strip() or "127.0.0.1"
    port = int(os.environ.get("TELEMETRY_WEB_PORT", "8080"))
    interval = parse_interval(os.environ.get("TELEMETRY_INTERVAL", "1h"), 3600) or 3600
    tz = int(os.environ.get("WEATHER_TIMEZONE_OFFSET", "6"))
    logger.info(f"📈 Страница телеметрии: http://{host}:{port}/ , база {db_path}")
    if host in ("0.0.0.0", "::"):
        logger.warning("⚠️  Страница без авторизации открыта на всех интерфейсах — задайте TELEMETRY_WEB_HOST "
                       "адресом в локальной сети")
    web.run_app(make_app(db_path, interval, tz), host=host, port=port, print=None)


if __name__ == "__main__":
    main()
