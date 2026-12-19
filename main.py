import asyncio
import datetime
import io
import json
import logging
import os
import random
import sys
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
DOWNLOAD_TIMEOUT = 180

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


async def find_working_proxy():
    lines = []

    for path in (PROXY_FILE, MTPROTO_FILE):
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8-sig") as file:
                lines.extend(file.readlines())

    if not lines:
        logger.error(
            f"Файлы {PROXY_FILE} и {MTPROTO_FILE} не найдены "
            "или пусты."
        )
        return None

    logger.info(
        f"Файл {PROXY_FILE} существует: "
        f"{os.path.exists(PROXY_FILE)}"
    )

    logger.info(
        f"Файл {MTPROTO_FILE} существует: "
        f"{os.path.exists(MTPROTO_FILE)}"
    )

    logger.info(
        f"Всего строк в списке lines: {len(lines)}"
    )

    for index, line in enumerate(lines, start=1):
        logger.info(f"Строка {index}: {line!r}")

    random.shuffle(lines)

    # Не скрываем ошибки Telethon во время диагностики.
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
        "Ни один SOCKS5 или MTProto-прокси "
        "не оказался рабочим."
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

async def forward_latest_posts(user_client, bot_client):
    while True:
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
                        f"\n\nИсточник: "
                        f"https://t.me/c/"
                        f"{str(channel).replace('-100', '')}/"
                        f"{message.id}"
                    )

                    full_caption = truncate_text(
                        caption,
                        source,
                        1024,
                    )

                    success = False
                    max_id_in_album = message.id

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

                                album.sort(
                                    key=lambda item: item.id
                                )

                                processed_groups.add(
                                    message.grouped_id
                                )

                                max_id_in_album = max(
                                    item.id for item in album
                                )

                            else:
                                album = [message]

                            media_size = 0

                            if (
                                message.document
                                and message.document.size
                            ):
                                media_size = message.document.size

                            if (
                                media_size > MAX_BOT_SIZE
                                and len(album) == 1
                            ):
                                success = await send_media_via_media_ref(
                                    user_client,
                                    message,
                                    full_caption,
                                )

                            else:
                                files_data = []

                                for album_message in album:
                                    file_object, filename = (
                                        await download_media_bytes(
                                            user_client,
                                            album_message,
                                        )
                                    )

                                    if file_object:
                                        files_data.append(
                                            (file_object, filename)
                                        )

                                if files_data:
                                    success = await send_media_safely(
                                        user_client,
                                        bot_client,
                                        message,
                                        files_data,
                                        full_caption,
                                    )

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

                    elif full_caption:
                        try:
                            await bot_client.send_message(
                                TARGET_CHAT_ID,
                                full_caption,
                            )
                            success = True

                        except FloodWaitError as error:
                            await asyncio.sleep(error.seconds)

                        except Exception as error:
                            logger.error(
                                f"[SEND] Ошибка текста "
                                f"id={message.id}: {error}"
                            )

                    if success:
                        last_post_ids[channel] = max_id_in_album
                        save_last_ids(last_post_ids)
                    else:
                        logger.warning(
                            f"[SKIP] Пост id={message.id} "
                            "не обработан."
                        )

            except Exception as error:
                logger.error(
                    f"Ошибка при обработке канала {channel}: {error}",
                    exc_info=True,
                )

        logger.info(
            "Цикл завершен. Ожидание 300 секунд."
        )

        await asyncio.sleep(300)


# ============================================================
# MAIN
# ============================================================

async def main():
    logger.info("Поиск рабочего прокси...")

    working_proxy = await find_working_proxy()

    if not working_proxy:
        logger.error(
            "Не удалось найти рабочий прокси. "
            "Завершение работы."
        )
        return

    logger.info(
        f"Выбран прокси: "
        f"{working_proxy[1]}:{working_proxy[2]}"
    )

    if working_proxy[0] == "mtproto":
        original_secret = working_proxy[3]
        normalized_secret = normalize_mtproto_secret(
            original_secret
        )

        logger.info("Тип прокси: MTProto")
        logger.info(
            f"Исходная длина секрета: "
            f"{len(original_secret)}"
        )
        logger.info(
            f"Нормализованная длина секрета: "
            f"{len(normalized_secret)}"
        )

    else:
        logger.info("Тип прокси: SOCKS5")

    client_kwargs = build_client_kwargs(working_proxy)

    user_client = TelegramClient(
        "user_session",
        **client_kwargs,
    )

    bot_client = TelegramClient(
        "bot_session",
        **client_kwargs,
    )

    try:
        await user_client.start()
        logger.info(
            "user_client успешно авторизован"
        )

        await bot_client.start(
            bot_token=BOT_TOKEN
        )
        logger.info(
            "bot_client успешно авторизован"
        )

        await forward_latest_posts(
            user_client,
            bot_client,
        )

    except KeyboardInterrupt:
        logger.info(
            "Парсер остановлен пользователем"
        )

    except Exception as error:
        logger.error(
            f"Критическая ошибка: {error}",
            exc_info=True,
        )

    finally:
        await user_client.disconnect()
        await bot_client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())