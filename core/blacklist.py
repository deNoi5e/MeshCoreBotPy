"""Блэклист нод: тем, чьё имя подходит под маску, бот на команды не отвечает.

Маски как у файлов: `*` — любая последовательность символов (в том числе пустая),
`?` — один любой символ; остальные символы (в том числе `[`, `]`) — буквально.
Регистр не учитывается: `Wan*` подходит и к `WAN-1`, и к `wanderer`.
"""
import logging
import re
from pathlib import Path

from dotenv import dotenv_values

logger = logging.getLogger(__name__)

# Что бот отвечает ноде из блэклиста вместо выполнения команды.
BLACKLIST_REPLY = "ВЫ МЕНЯ ОБЗЫВАЛИ. НЕ БУДУ ОТВЕЧАТЬ"


def _mask_to_regex(mask: str) -> re.Pattern:
    parts = []
    for ch in mask:
        if ch == "*":
            parts.append(".*")
        elif ch == "?":
            parts.append(".")
        else:
            parts.append(re.escape(ch))
    return re.compile("".join(parts), re.IGNORECASE | re.DOTALL)


def parse_blacklist(value: str) -> list[re.Pattern]:
    """Маски через запятую → список скомпилированных шаблонов (пустые пропускаются)."""
    return [_mask_to_regex(m.strip()) for m in value.split(",") if m.strip()]


def is_blacklisted(name: str, patterns: list[re.Pattern]) -> bool:
    """Имя ноды целиком подходит под одну из масок."""
    name = name.strip()
    if not name:
        return False
    return any(p.fullmatch(name) for p in patterns)


class WatchedBlacklist:
    """Блэклист, который сам перечитывается при изменении `.env` (без перезапуска бота).

    Значение `BLACKLIST_NODES` берётся из файла, а не из окружения процесса: окружение
    читается один раз при старте. Файл проверяется по времени изменения и размеру при
    каждом обращении (один `stat`) — отдельного опроса по таймеру не нужно, список
    нужен только в момент прихода команды. Файл не читается (нет, занят, кривой) —
    остаётся прежний список; не было и его — значение из окружения процесса.
    """

    def __init__(self, env_path: Path, initial: str = ""):
        self._path = env_path
        self._patterns = parse_blacklist(initial)
        self._raw = initial.strip()
        self._stamp: tuple[int, int] | None = None
        self._refresh(first=True)
        logger.info(f"🚫 Блэклист при старте: {self._describe()}")

    def _describe(self) -> str:
        masks = [m.strip() for m in self._raw.split(",") if m.strip()]
        if not masks:
            return "пусто"
        return f"{len(masks)} шт.: " + ", ".join(masks)

    def __bool__(self) -> bool:
        self._refresh()
        return bool(self._patterns)

    @property
    def patterns(self) -> list[re.Pattern]:
        self._refresh()
        return self._patterns

    def _refresh(self, first: bool = False) -> None:
        try:
            st = self._path.stat()
        except OSError:
            return
        stamp = (st.st_mtime_ns, st.st_size)
        if stamp == self._stamp:
            return
        self._stamp = stamp
        try:
            value = dotenv_values(self._path).get("BLACKLIST_NODES")
        except (OSError, UnicodeDecodeError, ValueError) as e:
            logger.warning(f"⚠️  Не прочитать {self._path.name} для блэклиста: {e!r} — список прежний")
            return
        if value is None and first:
            return  # в файле ключа нет — остаётся значение из окружения процесса
        raw = (value or "").strip()
        if raw == self._raw:
            return
        self._patterns = parse_blacklist(raw)
        self._raw = raw
        if not first:
            logger.info(f"🚫 Блэклист обновлён из {self._path.name}: {self._describe()}")
