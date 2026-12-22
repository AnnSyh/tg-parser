import asyncio
import datetime
import io
import json
import logging
import os
import random
import sys
import time
import urllib.parse

from dotenv import load_dotenv
from telethon import TelegramClient, connection
from telethon.errors import FloodWaitError
from telethon.sessions import MemorySession
from telethon.tl.types import MessageMediaDocument, MessageMediaPhoto


# ============================================================
# НАСТРОЙКИ
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[
        logging.FileHandler("parser.log", encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)

logger = logging.getLogger(__name__)

load_dotenv()

try:
    API_ID = int(os.getenv("API_ID", ""))
except ValueError as error:
    raise RuntimeError(
        "Переменная API_ID отсутствует или имеет неправильный формат"
    ) from error

API_HASH = os.getenv("API_HASH")
BOT_TOKEN = os.getenv("BOT_TOKEN")

try:
    TARGET_CHAT_ID = int(os.getenv("TARGET_CHAT_ID", ""))
except ValueError as error:
    raise RuntimeError(
        "Переменная TARGET_CHAT_ID отсутствует или имеет неправильный формат"
    ) from error

if not API_HASH:
    raise RuntimeError("Переменная API_HASH не задана")

if not BOT_TOKEN:
    raise RuntimeError("Переменная BOT_TOKEN не задана")


STATE_FILE = "last_post_ids.json"
PROXY_FILE = "socks5.txt"
MTPROTO_FILE = "mtproto.txt"

MAX_BOT_SIZE = 50 * 1024 * 1024
# DOWNLOAD_TIMEOUT = 180
DOWNLOAD_TIMEOUT = 900

# Сколько сбоев подряд должно быть, чтобы переключить прокси
PROXY_FAIL_THRESHOLD = 2

# Минимальный интервал между попытками переключения (секунды),
# чтобы не спамить при полном отказе всех прокси
SWITCH_COOLDOWN = 60

CHANNELS = [-1001461849007]

START_DATE = datetime.datetime(
    2026,
    10,
    10,
    0,
    0,
    0,
    tzinfo=datetime.timezone.utc,
)

os.makedirs("temp_media", exist_ok=True)


# ============================================================
# СОСТОЯНИЕ
# ============================================================

def load_last_ids():
    if not os.path.exists(STATE_FILE):
        return {}

    try:
        with open(STATE_FILE, "r", encoding="utf-8") as file:
            data = json.load(file)

        return {
            int(channel_id): int(post_id)
            for channel_id, post_id in data.items()
        }

    except Exception as error:
        logger.warning(
            f"Не удалось загрузить {STATE_FILE}: {error}. "
            "Начинаем с нуля."
        )
        return {}


def save_last_ids(ids):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as file:
            json.dump(ids, file, ensure_ascii=False, indent=2)

    except Exception as error:
        logger.error(
            f"Не удалось сохранить {STATE_FILE}: {error}"
        )


last_post_ids = load_last_ids()


# ============================================================
# ПРОКСИ
# ============================================================

def parse_proxy_line(line):
    """
    Поддерживаемые форматы:

    SOCKS5:
        host:port

    MTProto:
        host:port:secret

    MTProto-ссылка:
        https://t.me/proxy?server=...&port=...&secret=...
        tg://proxy?server=...&port=...&secret=...
    """

    line = line.strip()

    if not line or line.startswith("#"):
        return None

    if "t.me/proxy" in line or "tg://proxy" in line:
        try:
            parsed_url = urllib.parse.urlparse(line)
            params = urllib.parse.parse_qs(parsed_url.query)

            host = params.get("server", [""])[0]
            port = params.get("port", [""])[0]
            secret = params.get("secret", [""])[0]

            if not host or not port or not secret:
                return None

            return (
                "mtproto",
                host,
                int(port),
                secret,
            )

        except (ValueError, TypeError):
            return None

    parts = line.split(":")

    if len(parts) == 2:
        try:
            return (
                "socks5",
                parts[0],
                int(parts[1]),
            )
        except ValueError:
            return None

    if len(parts) == 3:
        try:
            return (
                "mtproto",
                parts[0],
                int(parts[1]),
                parts[2],
            )
        except ValueError:
            return None

    return None


def normalize_mtproto_secret(secret):
    """
    Нормализует расширенный MTProto-секрет.

    Например:

        ee + 32 hex-символа секрета + домен

    превращается в обычные 32 hex-символа.

    Telethon использует первые 16 байт секрета.
    """

    secret = secret.strip().lower()

    if secret.startswith("ee") or secret.startswith("dd"):
        secret = secret[2:]

    secret = secret[:32]

    if len(secret) != 32:
        raise ValueError(
            "Секрет MTProto должен содержать минимум "
            "32 hex-символа после префикса"
        )

    try:
        bytes.fromhex(secret)
    except ValueError as error:
        raise ValueError(
            "Секрет MTProto содержит недопустимые символы"
        ) from error

    return secret


def make_telethon_proxy(proxy_tuple):
    """
    Возвращает прокси в формате Telethon.

    Для MTProto используется кортеж:

        (host, port, secret)

    Для SOCKS5 используется словарь.
    """

    if proxy_tuple[0] == "mtproto":
        secret = normalize_mtproto_secret(proxy_tuple[3])

        return (
            proxy_tuple[1],
            proxy_tuple[2],
            secret,
        )

    return {
        "proxy_type": "socks5",
        "addr": proxy_tuple[1],
        "port": proxy_tuple[2],
    }


def build_client_kwargs(proxy_tuple):
    kwargs = {
        "api_id": API_ID,
        "api_hash": API_HASH,
        "proxy": make_telethon_proxy(proxy_tuple),
        "connection_retries": 3,
        "timeout": 15,
    }

    if proxy_tuple[0] == "mtproto":
        kwargs["connection"] = (
            connection.ConnectionTcpMTProxyRandomizedIntermediate
        )

    return kwargs


async def test_proxy(proxy_tuple):
    """
    Проверяет MTProto/SOCKS5-прокси.

    Для MTProto используется:
        ConnectionTcpMTProxyRandomizedIntermediate
        proxy=(host, port, secret)
    """

    client = None

    try:
        kwargs = build_client_kwargs(proxy_tuple)
        kwargs["connection_retries"] = 0
        kwargs["timeout"] = 15

        client = TelegramClient(
            MemorySession(),
            **kwargs,
        )

        logger.info(
            f"Проверка {proxy_tuple[0]}-прокси "
            f"{proxy_tuple[1]}:{proxy_tuple[2]}"
        )

        await client.connect()

        if not client.is_connected():
            logger.warning(
                f"Telethon не подключился к "
                f"{proxy_tuple[1]}:{proxy_tuple[2]}"
            )
            return False

        logger.info(
            f"Прокси успешно проверен: "
            f"{proxy_tuple[1]}:{proxy_tuple[2]}"
        )

        return True

    except Exception as error:
        logger.warning(
            f"Ошибка проверки прокси "
            f"{proxy_tuple[1]}:{proxy_tuple[2]}: "
            f"{type(error).__name__}: {error}",
            exc_info=True,
        )
        return False

    finally:
        if client is not None:
            try:
                await client.disconnect()
            except Exception:
                pass


# ============================================================
# ГЛОБАЛЬНОЕ СОСТОЯНИЕ КЛИЕНТОВ И ПРОКСИ
# ============================================================

user_client = None
bot_client = None
current_proxy = None
all_proxies = []          # все распознанные прокси
failed_proxies = set()    # (host, port) помеченных как битые
failure_counts = {}       # (host, port) -> число сбоев
last_switch_attempt_ts = 0.0


def proxy_key(proxy):
    """Уникальный ключ прокси (хост, порт)."""
    return (proxy[1], proxy[2])


def mark_proxy_failure(proxy):
    """Увеличивает счётчик сбоев прокси. После порога — помечает битым."""
    if proxy is None:
        return

    key = proxy_key(proxy)
    failure_counts[key] = failure_counts.get(key, 0) + 1

    logger.warning(
        f"Прокси {key[0]}:{key[1]} получил сбой "
        f"({failure_counts[key]}/{PROXY_FAIL_THRESHOLD})"
    )

    if failure_counts[key] >= PROXY_FAIL_THRESHOLD:
        failed_proxies.add(key)
        logger.error(
            f"Прокси {key[0]}:{key[1]} помечен как НЕРАБОЧИЙ "
            f"после {PROXY_FAIL_THRESHOLD} сбоев подряд"
        )


def reset_proxy_failure(proxy):
    """Сбрасывает счётчик сбоев (после успешной операции)."""
    if proxy is None:
        return
    failure_counts[proxy_key(proxy)] = 0


async def connect_clients_with_proxy(proxy):
    """
    Создаёт новые клиенты с указанным прокси и авторизует их.
    Только ПОСЛЕ успешной авторизации отключает старые клиенты
    и подменяет глобальные переменные.

    Если создание/авторизация новых клиентов падает — старые
    клиенты остаются живыми, глобалы не обнуляются.
    """
    global user_client, bot_client, current_proxy

    kwargs = build_client_kwargs(proxy)

    new_user = TelegramClient("user_session", **kwargs)
    new_bot = TelegramClient("bot_session", **kwargs)

    # 1. Пытаемся поднять новых клиентов, НЕ трогая старых
    try:
        await new_user.start()
        logger.info(
            f"user_client успешно авторизован "
            f"(прокси {proxy[1]}:{proxy[2]})"
        )

        await new_bot.start(bot_token=BOT_TOKEN)
        logger.info(
            f"bot_client успешно авторизован "
            f"(прокси {proxy[1]}:{proxy[2]})"
        )

    except Exception:
        # Что-то упало — чистим то, что успели создать,
        # и пробрасываем исключение наверх.
        # Старые клиенты остаются живыми.
        for client in (new_user, new_bot):
            try:
                await client.disconnect()
            except Exception:
                pass
        raise

    # 2. Новые клиенты готовы — теперь можно отключить старых
    old_user, old_bot = user_client, bot_client

    user_client = new_user
    bot_client = new_bot
    current_proxy = proxy

    for old in (old_user, old_bot):
        if old is not None:
            try:
                await old.disconnect()
            except Exception as error:
                logger.warning(
                    f"Ошибка отключения старого клиента: {error}"
                )


async def switch_to_next_proxy():
    """
    Ищет следующий рабочий прокси (исключая битые и текущий),
    пересоздаёт клиентов с ним.
    Возвращает True, если удалось переключиться.
    """
    global current_proxy

    current_key = proxy_key(current_proxy) if current_proxy else None

    candidates = [
        p for p in all_proxies
        if proxy_key(p) not in failed_proxies
        and proxy_key(p) != current_key
    ]

    # Если все прокси «битые» — сбрасываем счётчики и пробуем заново
    if not candidates:
        logger.warning(
            "Все прокси помечены как битые — сбрасываем "
            "счётчики и пробуем снова"
        )
        failed_proxies.clear()
        failure_counts.clear()
        candidates = [
            p for p in all_proxies
            if proxy_key(p) != current_key
        ]

    if not candidates:
        logger.error("Нет альтернативных прокси для переключения")
        return False

    random.shuffle(candidates)

    for candidate in candidates:
        logger.info(
            f"Попытка переключения на {candidate[1]}:{candidate[2]} "
            f"(тип {candidate[0]})"
        )

        if not await test_proxy(candidate):
            mark_proxy_failure(candidate)
            continue

        try:
            await connect_clients_with_proxy(candidate)
            logger.info(
                f"✅ Переключились на прокси "
                f"{candidate[1]}:{candidate[2]}"
            )
            return True

        except Exception as error:
            logger.error(f"Не удалось переключиться: {error}")
            mark_proxy_failure(candidate)

    logger.error("Не удалось найти рабочий прокси для переключения")
    return False


async def find_working_proxy():
    global all_proxies

    lines = []

    for path in (PROXY_FILE, MTPROTO_FILE):
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8-sig") as file:
                lines.extend(file.readlines())

    if not lines:
        logger.error(
            f"Файлы {PROXY_FILE} и {MTPROTO_FILE} не найдены или пусты."
        )
        return None

    logger.info(
        f"Файл {PROXY_FILE} существует: {os.path.exists(PROXY_FILE)}"
    )
    logger.info(
        f"Файл {MTPROTO_FILE} существует: {os.path.exists(MTPROTO_FILE)}"
    )
    logger.info(f"Всего строк в списке lines: {len(lines)}")

    for index, line in enumerate(lines, start=1):
        logger.info(f"Строка {index}: {line!r}")

    random.shuffle(lines)
    logging.getLogger("telethon").setLevel(logging.INFO)

    valid_proxies = []
    tasks = []

    for line in lines:
        proxy = parse_proxy_line(line)
        if proxy is None:
            logger.warning(
                f"Не удалось распознать прокси: {line.strip()}"
            )
            continue
        valid_proxies.append(proxy)
        tasks.append(test_proxy(proxy))

    if not tasks:
        logger.error("В списках нет распознаваемых прокси.")
        return None

    # >>> ВАЖНО: сохраняем ВСЕ прокси для будущего переключения
    all_proxies = list(valid_proxies)

    results = await asyncio.gather(*tasks)

    for index, is_working in enumerate(results):
        if not is_working:
            continue
        proxy = valid_proxies[index]
        logger.info(
            f"Найден рабочий {proxy[0]}-прокси: "
            f"{proxy[1]}:{proxy[2]}"
        )
        return proxy

    logger.error(
        "Ни один SOCKS5 или MTProto-прокси не оказался рабочим."
    )
    return None


# ============================================================
# МЕДИА И ТЕКСТ
# ============================================================

def truncate_text(text, source, max_length=1024):
    if len(text) + len(source) <= max_length:
        return text + source

    available_length = max_length - len(source) - 3

    if available_length <= 0:
        return source[:max_length]

    return text[:available_length] + "..." + source


def get_media_type(message):
    if not message.media:
        return "none"

    if isinstance(message.media, MessageMediaPhoto):
        return "photo"

    if isinstance(message.media, MessageMediaDocument):
        if message.video:
            return "video"

        return "document"

    return "other"


async def download_media_bytes(user_client, message):
    try:
        media_type = get_media_type(message)
        extension = ".bin"

        if media_type == "photo":
            extension = ".jpg"

        elif media_type == "video":
            extension = ".mp4"

        elif (
            media_type == "document"
            and message.document
            and message.document.file_name
        ):
            extension = (
                os.path.splitext(message.document.file_name)[1]
                or ".bin"
            )

        filename = f"media_{message.id}{extension}"

        logger.info(
            f"[DOWNLOAD] Скачивание id={message.id}, "
            f"тип={media_type}"
        )

        media_bytes = await asyncio.wait_for(
            user_client.download_media(
                message,
                file=bytes,
            ),
            timeout=DOWNLOAD_TIMEOUT,
        )

        if not media_bytes:
            return None, None

        file_object = io.BytesIO(media_bytes)
        file_object.seek(0)
        file_object.name = filename

        return file_object, filename

    except asyncio.TimeoutError:
        logger.error(
            f"[DOWNLOAD] Таймаут для id={message.id}"
        )
        return None, None

    except Exception as error:
        logger.error(
            f"[DOWNLOAD] Ошибка id={message.id}: {error}"
        )
        return None, None


async def send_media_safely(
    user_client,
    bot_client,
    message,
    files_data,
    full_caption,
):
    try:
        media_type = get_media_type(message)
        prepared_files = []

        for file_object, filename in files_data:
            if not getattr(file_object, "name", None):
                file_object.name = filename

            prepared_files.append(file_object)

        total_size = sum(
            file_object.getbuffer().nbytes
            for file_object in prepared_files
        )

        if total_size > MAX_BOT_SIZE:
            client = user_client
            client_name = "user"
        else:
            client = bot_client
            client_name = "bot"

        caption = full_caption if full_caption else None

        if len(prepared_files) == 1:
            await client.send_file(
                TARGET_CHAT_ID,
                prepared_files[0],
                caption=caption,
                force_document=(media_type == "document"),
            )
        else:
            await client.send_file(
                TARGET_CHAT_ID,
                prepared_files,
                caption=caption,
            )

        logger.info(
            f"[SEND] Успешно отправлено id={message.id} "
            f"через {client_name}"
        )

        return True

    except FloodWaitError as error:
        logger.warning(
            f"Flood wait: {error.seconds} секунд"
        )
        await asyncio.sleep(error.seconds)
        return False

    except Exception as error:
        logger.error(
            f"[SEND] Ошибка отправки id={message.id}: {error}"
        )
        return False


async def send_media_via_media_ref(
    user_client,
    message,
    full_caption,
):
    try:
        await user_client.send_file(
            TARGET_CHAT_ID,
            message.media,
            caption=(
                full_caption
                if full_caption
                else None
            ),
        )
        return True

    except Exception as error:
        logger.error(
            f"[MEDIA_REF] Ошибка id={message.id}: {error}"
        )
        return False


# ============================================================
# ОБРАБОТКА ПОСТОВ
# ============================================================

async def forward_latest_posts():
    # Используем глобальные user_client и bot_client
    global last_switch_attempt_ts

    consecutive_failures = 0

    while True:
        proxy_switched = False

        for channel in CHANNELS:
            try:
                entity = await user_client.get_entity(channel)

                last_id = last_post_ids.get(channel, 0)
                messages = []

                async for message in user_client.iter_messages(
                    entity,
                    min_id=last_id,
                ):
                    if message.date < START_DATE:
                        break
                    messages.append(message)

                messages.reverse()

                if not messages:
                    logger.info(
                        f"Нет новых сообщений в канале {channel} "
                        f"(last_id={last_id})"
                    )
                    continue

                logger.info(
                    f"Найдено новых сообщений: {len(messages)}"
                )

                processed_groups = set()

                for message in messages:
                    if message.id <= last_post_ids.get(channel, 0):
                        continue

                    if (
                        message.grouped_id
                        and message.grouped_id in processed_groups
                    ):
                        continue

                    caption = (message.message or "").strip()
                    source = (
                        f"\n\nИсточник: https://t.me/c/"
                        f"{str(channel).replace('-100', '')}/{message.id}"
                    )
                    full_caption = truncate_text(caption, source, 1024)

                    success = False
                    max_id_in_album = message.id
                    was_media_failure = False

                    if message.media:
                        try:
                            if message.grouped_id:
                                album = [message]
                                async for album_message in (
                                    user_client.iter_messages(
                                        entity,
                                        min_id=message.id - 20,
                                        max_id=message.id + 20,
                                    )
                                ):
                                    if (
                                        album_message.grouped_id
                                        == message.grouped_id
                                        and album_message.id != message.id
                                    ):
                                        album.append(album_message)

                                album.sort(key=lambda item: item.id)
                                processed_groups.add(message.grouped_id)
                                max_id_in_album = max(
                                    item.id for item in album
                                )
                            else:
                                album = [message]

                            media_size = 0
                            if message.document and message.document.size:
                                media_size = message.document.size

                            if (
                                media_size > MAX_BOT_SIZE
                                and len(album) == 1
                            ):
                                success = await send_media_via_media_ref(
                                    user_client, message, full_caption
                                )
                                if not success:
                                    was_media_failure = True
                            else:
                                files_data = []
                                all_downloaded = True

                                for album_message in album:
                                    file_object, filename = (
                                        await download_media_bytes(
                                            user_client, album_message
                                        )
                                    )
                                    if file_object:
                                        files_data.append(
                                            (file_object, filename)
                                        )
                                    else:
                                        all_downloaded = False

                                if files_data and all_downloaded:
                                    success = await send_media_safely(
                                        user_client,
                                        bot_client,
                                        message,
                                        files_data,
                                        full_caption,
                                    )
                                else:
                                    was_media_failure = True

                                for file_object, _ in files_data:
                                    try:
                                        file_object.close()
                                    except Exception:
                                        pass

                        except Exception as error:
                            logger.error(
                                f"[MAIN] Ошибка медиа "
                                f"id={message.id}: {error}"
                            )
                            was_media_failure = True

                    elif full_caption:
                        try:
                            await bot_client.send_message(
                                TARGET_CHAT_ID, full_caption
                            )
                            success = True
                        except FloodWaitError as error:
                            await asyncio.sleep(error.seconds)
                        except Exception as error:
                            logger.error(
                                f"[SEND] Ошибка текста "
                                f"id={message.id}: {error}"
                            )

                    # =================================================
                    # Учёт сбоев и переключение прокси
                    # =================================================
                    if success:
                        consecutive_failures = 0
                        reset_proxy_failure(current_proxy)
                        last_post_ids[channel] = max_id_in_album
                        save_last_ids(last_post_ids)
                    else:
                        logger.warning(
                            f"[SKIP] Пост id={message.id} "
                            "не обработан."
                        )

                        if was_media_failure:
                            consecutive_failures += 1
                            mark_proxy_failure(current_proxy)

                            if (
                                consecutive_failures
                                >= PROXY_FAIL_THRESHOLD
                            ):
                                now = time.time()

                                if (
                                    now - last_switch_attempt_ts
                                    >= SWITCH_COOLDOWN
                                ):
                                    last_switch_attempt_ts = now

                                    logger.warning(
                                        f"⚠ Сбоев подряд: "
                                        f"{consecutive_failures}. "
                                        "Переключаем прокси..."
                                    )

                                    if await switch_to_next_proxy():
                                        consecutive_failures = 0
                                        proxy_switched = True
                                        break  # выходим из цикла сообщений
                                    else:
                                        logger.warning(
                                            "Переключение не удалось — "
                                            "продолжаем со старым прокси "
                                            f"({current_proxy[1]}:"
                                            f"{current_proxy[2]})"
                                        )
                                else:
                                    logger.debug(
                                        "Пропускаем переключение — "
                                        "cooldown ещё не истёк"
                                    )

                if proxy_switched:
                    break  # выходим из цикла каналов

            except Exception as error:
                logger.error(
                    f"Ошибка при обработке канала {channel}: {error}",
                    exc_info=True,
                )

        if proxy_switched:
            logger.info(
                "Прокси переключён — повторяем цикл немедленно "
                "(необработанный пост будет взят заново)"
            )
            continue  # не спим, сразу продолжаем

        logger.info("Цикл завершен. Ожидание 300 секунд.")
        await asyncio.sleep(300)


# ============================================================
# MAIN
# ============================================================

async def main():
    logger.info("Поиск рабочего прокси...")

    working_proxy = await find_working_proxy()

    if not working_proxy:
        logger.error(
            "Не удалось найти рабочий прокси. Завершение работы."
        )
        return

    logger.info(
        f"Выбран прокси: {working_proxy[1]}:{working_proxy[2]}"
    )

    if working_proxy[0] == "mtproto":
        original_secret = working_proxy[3]
        normalized_secret = normalize_mtproto_secret(original_secret)
        logger.info("Тип прокси: MTProto")
        logger.info(f"Исходная длина секрета: {len(original_secret)}")
        logger.info(
            f"Нормализованная длина секрета: "
            f"{len(normalized_secret)}"
        )
    else:
        logger.info("Тип прокси: SOCKS5")

    try:
        await connect_clients_with_proxy(working_proxy)
        await forward_latest_posts()

    except KeyboardInterrupt:
        logger.info("Парсер остановлен пользователем")

    except Exception as error:
        logger.error(
            f"Критическая ошибка: {error}",
            exc_info=True,
        )

    finally:
        if user_client is not None:
            try:
                await user_client.disconnect()
            except Exception:
                pass
        if bot_client is not None:
            try:
                await bot_client.disconnect()
            except Exception:
                pass


if __name__ == "__main__":
    asyncio.run(main())