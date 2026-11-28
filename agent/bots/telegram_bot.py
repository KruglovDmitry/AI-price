"""Telegram-бот: текст/голос → агент → КП (.docx)."""

from __future__ import annotations

import logging
import os
import re
import socket
import tempfile
from datetime import datetime
from pathlib import Path

# На сервере нет маршрута IPv6, а api.telegram.org отдаёт AAAA.
# httpx тогда падает с Network unreachable ещё до IPv4.
_orig_getaddrinfo = socket.getaddrinfo


def _ipv4_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    if family == 0:
        family = socket.AF_INET
    return _orig_getaddrinfo(host, port, family, type, proto, flags)


socket.getaddrinfo = _ipv4_getaddrinfo

from dotenv import load_dotenv
from langchain_core.messages import AIMessage, HumanMessage
from telegram import Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from .cable_selection import (
    CALLBACK_PATTERN,
    cable_start_keyboard,
    handle_cable_button,
    start_cable_selection,
)

ROOT_DIR = Path(__file__).resolve().parents[2]
load_dotenv(ROOT_DIR / ".env")

from agent.core import agent_executor, cable_selector_tool  # noqa: E402
from agent.services import token_service  # noqa: E402
from agent.services.proposal import pop_last_proposal_path  # noqa: E402
from agent.utils import speech_to_text_yandex  # noqa: E402

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
if not TELEGRAM_BOT_TOKEN:
    raise ValueError("Необходимо установить TELEGRAM_BOT_TOKEN в .env")

YANDEX_FOLDER_ID = os.getenv("YANDEX_FOLDER_ID")
YANDEX_OAUTH_TOKEN = os.getenv("YANDEX_OAUTH_TOKEN")
YANDEX_API_KEY = (os.getenv("YANDEX_API_KEY") or "").strip()

yandex_token_service = None
if YANDEX_API_KEY:
    logger.info("Yandex STT: используется API-ключ сервисного аккаунта")
elif YANDEX_FOLDER_ID and YANDEX_OAUTH_TOKEN:
    yandex_token_service = token_service.TokenManager(
        YANDEX_OAUTH_TOKEN,
        token_file=str(ROOT_DIR / "tokens.json"),
    )
    logger.warning(
        "Yandex STT: API-ключ не задан, используется OAuth. "
        "Новые OAuth-токены Яндекс с 1 июня 2026 не принимает"
    )
else:
    logger.warning("YANDEX_API_KEY не задан — голосовые сообщения недоступны")

chat_histories: dict[int, list] = {}
HISTORY_LIMIT = 30

DOCX_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[\\/]|/)[^\s\"']+\.docx|output[\\/][^\s\"']+\.docx",
    re.IGNORECASE,
)

START_TEXT = (
    "Здравствуйте! Я помогу подобрать оборудование из прайса и собрать "
    "коммерческое предложение.\n\n"
    "Напишите или надиктуйте, что нужно, например:\n"
    "«КП на анализатор спектра HSP18 и опцию 5G NR, по 1 шт»."
)


def _history_for(user_id: int) -> list:
    return chat_histories.setdefault(user_id, [])


def _trim_history(user_id: int) -> None:
    hist = chat_histories.get(user_id, [])
    if len(hist) > HISTORY_LIMIT:
        chat_histories[user_id] = hist[-HISTORY_LIMIT:]


def _find_docx_path(agent_result: dict) -> str | None:
    path = pop_last_proposal_path()
    if path and Path(path).exists():
        return path

    for step in agent_result.get("intermediate_steps") or []:
        try:
            observation = step[1]
        except (TypeError, IndexError):
            continue
        text = observation if isinstance(observation, str) else str(observation)
        match = DOCX_PATH_RE.search(text)
        if match and Path(match.group(0)).exists():
            return match.group(0)

    match = DOCX_PATH_RE.search(agent_result.get("output") or "")
    if match and Path(match.group(0)).exists():
        return match.group(0)
    return None


async def run_agent(user_id: int, text: str) -> dict:
    current_date = datetime.now().strftime("%d.%m.%Y")
    history = _history_for(user_id)
    result = await agent_executor.ainvoke(
        {
            "input": text,
            "chat_history": history,
            "current_date": current_date,
        }
    )
    history.append(HumanMessage(content=text))
    history.append(AIMessage(content=result.get("output") or ""))
    _trim_history(user_id)
    return result


async def reply_with_agent(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    user = update.message.from_user
    user_id = user.id if user else 0
    try:
        result = await run_agent(user_id, text)
    except Exception:
        logger.exception("Ошибка агента")
        await update.message.reply_text("Произошла внутренняя ошибка. Попробуйте ещё раз.")
        return

    if any(action.tool == cable_selector_tool.name for action, _ in result["intermediate_steps"]):
        await start_cable_selection(update, context)
        return

    output = (result.get("output") or "").strip() or "Готово."
    docx_path = _find_docx_path(result)

    await update.message.reply_text(output)

    if docx_path:
        try:
            with open(docx_path, "rb") as doc_file:
                await update.message.reply_document(
                    document=doc_file,
                    filename=Path(docx_path).name,
                    caption="Коммерческое предложение",
                )
        except Exception:
            logger.exception("Не удалось отправить файл КП")
            await update.message.reply_text(
                f"КП сформировано, но не удалось отправить файл. Путь: {docx_path}"
            )


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Exception while handling an update:", exc_info=context.error)
    if isinstance(update, Update) and update.message:
        await update.message.reply_text("Произошла внутренняя ошибка. Попробуйте ещё раз.")


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(START_TEXT, reply_markup=cable_start_keyboard())


async def handle_text_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (update.message.text or "").strip()
    if not text:
        await update.message.reply_text(
            "Пришлите текст или голосовое сообщение с запросом на КП."
        )
        return
    await reply_with_agent(update, context, text)


async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not YANDEX_API_KEY and not yandex_token_service:
        await update.message.reply_text(
            "Голосовые сообщения сейчас недоступны: не задан YANDEX_API_KEY."
        )
        return

    try:
        with tempfile.TemporaryDirectory() as tmp:
            file_path = str(Path(tmp) / "voice_message.ogg")
            voice_file = await update.message.voice.get_file()
            await voice_file.download_to_drive(file_path)
            iam_token = None
            if not YANDEX_API_KEY and yandex_token_service is not None:
                iam_token = yandex_token_service.get_valid_token()
                if not iam_token:
                    await update.message.reply_text(
                        "Голос не распознан: OAuth-токен Яндекса недействителен. "
                        "Нужен API-ключ сервисного аккаунта в YANDEX_API_KEY."
                    )
                    return
            text = speech_to_text_yandex(
                file_path,
                api_key=YANDEX_API_KEY or None,
                folder_id=YANDEX_FOLDER_ID,
                iam_token=iam_token,
            )

        if not text:
            await update.message.reply_text(
                "Речь не распознана. Попробуйте ещё раз или напишите текстом."
            )
            return

        await update.message.reply_text(f"🎤 Распознано: {text}")
        await reply_with_agent(update, context, text)
    except Exception:
        logger.exception("Ошибка обработки голоса")
        await update.message.reply_text(
            "🔇 Ошибка обработки голоса. Попробуйте текстовое сообщение."
        )


async def _ensure_bot_user(application: Application) -> None:
    """Добирает getMe, если первый вызов к Telegram оборвался по таймауту.

    В python-telegram-bot 22.2 при TimedOut флаг initialized уже выставлен,
    повторный initialize() пропускает getMe, и старт падает на bot.id.
    """
    try:
        _ = application.bot.id
    except RuntimeError:
        logger.warning("Повторный getMe: первый запрос к Telegram не успел завершиться")
        await application.bot.get_me()


def main() -> None:
    logger.info("Запуск Telegram-бота...")
    app = (
        Application.builder()
        .token(TELEGRAM_BOT_TOKEN)
        .connect_timeout(30)
        .read_timeout(30)
        .write_timeout(30)
        .pool_timeout(30)
        .get_updates_connect_timeout(30)
        .get_updates_pool_timeout(30)
        .post_init(_ensure_bot_user)
        .build()
    )
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("cable", start_cable_selection))
    app.add_handler(CallbackQueryHandler(handle_cable_button, pattern=CALLBACK_PATTERN))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_message))
    app.add_handler(MessageHandler(filters.VOICE, handle_voice))
    app.add_error_handler(error_handler)
    app.run_polling()
    logger.info("Бот остановлен.")


if __name__ == "__main__":
    main()
