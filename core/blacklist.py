"""Блэклист нод: тем, чьё имя подходит под маску, бот на команды не отвечает.

Маски как у файлов: `*` — любая последовательность символов (в том числе пустая),
`?` — один любой символ; остальные символы (в том числе `[`, `]`) — буквально.
Регистр не учитывается: `Wan*` подходит и к `WAN-1`, и к `wanderer`.
"""
import re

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
