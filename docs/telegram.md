# Telegram: мост и чтение чужого канала

Вынесено из `CLAUDE.md` (раздел «Архитектура») без изменений текста. Корневой `CLAUDE.md` — только правила, нужные в большинстве задач.

## Мост с Telegram (`core/telegram_bridge.py`)

- Опционален: включается, только если заданы все три `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `TELEGRAM_CHANNEL_IDX`. Схема жёстко «один чат ↔ один канал MeshCore», без whitelist пользователей внутри чата и без поддержки нескольких пар.
- `telegram_bridge(mc, config)` — отдельная корутина, крутится через `asyncio.gather()` в `bot.py::main()` наравне с `listen()` и `weather_broadcast_scheduler()`.
- **Telegram → MeshCore**: long polling `getUpdates` (raw HTTPS через `aiohttp`, без сторонних Telegram-библиотек — по аналогии с `core/weather.py`/`core/traffic.py`). Сообщения не из `TELEGRAM_CHAT_ID` игнорируются. Текст прогоняется через тот же `core/commands.py::dispatch()`, что и обычные сообщения бота (значит, `/ping` и другие команды, отправленные из Telegram, работают как обычно); если это не команда — пересылается как `"{sender}: {text}"`. Результат идёт через `to_lat()` + `split_msg()` и `mc.commands.send_chan_msg()` с тем же `time.sleep(2.0)` между частями, что и обычные ответы.
- **MeshCore → Telegram**: не отдельный цикл — встроено в `process_message()` в `bot.py`: если сообщение пришло в `TELEGRAM_CHANNEL_IDX`, оно асинхронно (`asyncio.create_task`) уходит в Telegram через `send_to_telegram()`.
- **Защита от зацикливания эха**: оба направления отправки в один и тот же MeshCore-канал (обычные ответы бота из `process_message()` и сообщения, слетающие туда из Telegram-моста) регистрируют отправленный текст в общем `config["_own_channel_echoes"]: dict[text -> send_time]` (TTL 60 c). Приходящее сообщение с текстом из этого словаря не пересылается в Telegram повторно. Это единственный канал связи состояния между `bot.py` и `core/telegram_bridge.py` — оба модуля читают/пишут в один и тот же передаваемый `config`, а не импортируют друг у друга внутреннее состояние.

## Чтение чужого Telegram-канала (`core/telegram_userfeed.py`)

- Отдельная фича от `core/telegram_bridge.py` — решает другую задачу: `telegram_bridge` требует, чтобы бот был участником чата (работает через Bot API), а `telegram_userfeed` читает **любой публичный канал**, куда бот не добавлен, авторизуясь как обычный Telegram-пользователь (Telethon, протокол MTProto). Только приём: в исходный канал бот не пишет.
- Опционален: включается, только если заданы все четыре `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, `TELEGRAM_SOURCE_CHANNEL`, `TELEGRAM_USERFEED_CHANNEL_IDX`.
- `TELEGRAM_API_ID`/`TELEGRAM_API_HASH` — данные Telegram-приложения с https://my.telegram.org/apps, это **не токен бота**, а credentials для user-аккаунта.
- Перед первым запуском `bot.py` нужно один раз выполнить `python scripts/telegram_login.py` — интерактивно запрашивает номер телефона и код подтверждения, сохраняет сессию в файл `TELEGRAM_USER_SESSION` (по умолчанию `telegram_user.session`). Без этого файла `telegram_userfeed()` не сможет авторизоваться (интерактивный ввод внутри самого бота не предусмотрен — несовместимо с фоновым/Docker-запуском).
- `telegram_userfeed(mc, config)` — отдельная корутина, крутится через `asyncio.gather()` в `bot.py::main()` наравне с остальными. Подписывается на `NewMessage` в `TELEGRAM_SOURCE_CHANNEL` через `client.on(...)`, а не polling — Telethon сам держит сессию через `run_until_disconnected()`.
- Сообщения пересылаются как есть (`"{sender}: {text}"`), **не** прогоняются через `dispatch()` — это чужой контент, а не команды пользователя боту.
- Типовое применение — оповещения МЧС Омской области об угрозе БПЛА: `TELEGRAM_SOURCE_CHANNEL=@mchs_omsk`, `TELEGRAM_USERFEED_CHANNEL_IDX` указывает на отдельный канал тревог (не общий инфо-канал), чтобы люди могли подписаться конкретно на тревожные оповещения. У МЧС/РСЧС нет официального API для этих оповещений — их публичный Telegram-канал единственный практичный программный источник.
