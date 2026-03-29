import asyncio
import html
import logging
import os
import random
import time
from dataclasses import dataclass, field
from pathlib import Path

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update, User
from telegram.error import Forbidden, TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

logging.basicConfig(
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

TOPICS_FILE = Path(__file__).with_name("topics.txt")
MIN_PLAYERS = 3
JOIN_WINDOW_SECONDS = 30
JOIN_CALLBACK = "join_game"
EXTEND_CALLBACK = "extend_lobby"
START_NOW_CALLBACK = "start_now"
UNREACHABLE_WAIT_SECONDS = 30


def load_topics(path: Path) -> list[str]:
    if not path.exists():
        raise RuntimeError(f"Не найден файл с темами: {path}")

    topics = [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not topics:
        raise RuntimeError(f"Файл с темами пустой: {path}")
    return topics


TOPICS = load_topics(TOPICS_FILE)


@dataclass
class LobbyState:
    lobby_id: str
    message_id: int
    creator_id: int
    deadline_ts: float
    players: dict[int, str] = field(default_factory=dict)
    is_closed: bool = False


def player_name(user: User) -> str:
    if user.username:
        return f"{user.full_name} (@{user.username})"
    return user.full_name


def lobby_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Присоединиться", callback_data=JOIN_CALLBACK)],
            [
                InlineKeyboardButton("+30 секунд", callback_data=EXTEND_CALLBACK),
                InlineKeyboardButton("Старт сейчас", callback_data=START_NOW_CALLBACK),
            ],
        ]
    )


def format_lobby_text(players: list[str], seconds_left: int) -> str:
    roster = "\n".join(f"{idx}. {name}" for idx, name in enumerate(players, start=1))
    if not roster:
        roster = "Пока никого нет."
    return (
        "Новая игра Imposter.\n"
        f"Нажмите кнопку ниже, чтобы присоединиться. До старта: {seconds_left} сек.\n\n"
        "Участники:\n"
        f"{roster}"
    )


def get_lobby(context: ContextTypes.DEFAULT_TYPE) -> LobbyState | None:
    lobby = context.chat_data.get("lobby")
    if isinstance(lobby, LobbyState):
        return lobby
    return None


async def get_bot_username(application: Application) -> str | None:
    username = application.bot_data.get("bot_username")
    if isinstance(username, str) and username:
        return username

    me = await application.bot.get_me()
    if me.username:
        application.bot_data["bot_username"] = me.username
        return me.username
    return None


def deep_link(username: str, user_id: int) -> str:
    return f"https://t.me/{username}?start=enable_dm_{user_id}"


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Я бот для игры Imposter в группах.\n\n"
        "1) Добавьте бота в групповой чат.\n"
        "2) Запустите игру командой /newgame.\n"
        "3) За 30 секунд участники нажимают «Присоединиться».\n"
        "4) Создатель игры может продлить регистрацию на 30 секунд или стартовать досрочно.\n"
        "5) Я отправляю роли каждому в личку и публикую порядок хода в группе.\n\n"
        "Важно: чтобы получить роль, откройте чат с ботом в личке и нажмите /start."
    )


async def new_game(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat is None or update.effective_user is None or update.message is None:
        return

    if update.effective_chat.type == "private":
        await update.message.reply_text("Создайте игру в групповом чате: добавьте бота и отправьте /newgame там.")
        return

    current_lobby = get_lobby(context)
    if current_lobby and not current_lobby.is_closed:
        await update.message.reply_text("Набор уже идет. Дождитесь завершения текущих 30 секунд.")
        return

    lobby_id = str(random.getrandbits(64))
    deadline_ts = time.monotonic() + JOIN_WINDOW_SECONDS
    lobby_message = await update.message.reply_text(
        format_lobby_text([player_name(update.effective_user)], JOIN_WINDOW_SECONDS),
        reply_markup=lobby_keyboard(),
    )

    lobby = LobbyState(
        lobby_id=lobby_id,
        message_id=lobby_message.message_id,
        creator_id=update.effective_user.id,
        deadline_ts=deadline_ts,
        players={update.effective_user.id: player_name(update.effective_user)},
    )
    context.chat_data["lobby"] = lobby

    context.application.create_task(
        close_lobby_after_timeout(
            application=context.application,
            chat_id=update.effective_chat.id,
            lobby_id=lobby_id,
        )
    )


async def on_join(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or query.message is None or query.from_user is None:
        return

    lobby = get_lobby(context)
    if not lobby or lobby.is_closed:
        await query.answer("Набор уже завершен. Запустите /newgame.", show_alert=True)
        return

    user = query.from_user
    if user.id in lobby.players:
        await query.answer("Ты уже в игре.", show_alert=True)
        return

    lobby.players[user.id] = player_name(user)
    await query.answer("Ты в игре.")
    await refresh_lobby_message(context.application, query.message.chat.id, lobby)


async def on_extend_lobby(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or query.message is None or query.from_user is None:
        return

    lobby = get_lobby(context)
    if not lobby or lobby.is_closed:
        await query.answer("Набор уже завершен. Запустите /newgame.", show_alert=True)
        return

    if query.from_user.id != lobby.creator_id:
        await query.answer("Продлевать набор может только создатель игры.", show_alert=True)
        return

    lobby.deadline_ts += JOIN_WINDOW_SECONDS
    await query.answer("Регистрация продлена на 30 секунд.")
    await refresh_lobby_message(context.application, query.message.chat.id, lobby)


async def on_start_now(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or query.message is None or query.from_user is None:
        return

    lobby = get_lobby(context)
    if not lobby or lobby.is_closed:
        await query.answer("Набор уже завершен. Запустите /newgame.", show_alert=True)
        return

    if query.from_user.id != lobby.creator_id:
        await query.answer("Запустить досрочно может только создатель игры.", show_alert=True)
        return

    await query.answer("Запускаю игру.")
    await finalize_lobby(context.application, query.message.chat.id, lobby.lobby_id)


async def refresh_lobby_message(application: Application, chat_id: int, lobby: LobbyState) -> None:
    seconds_left = max(0, int(lobby.deadline_ts - time.monotonic()))
    try:
        await application.bot.edit_message_text(
            chat_id=chat_id,
            message_id=lobby.message_id,
            text=format_lobby_text(list(lobby.players.values()), seconds_left),
            reply_markup=lobby_keyboard(),
        )
    except TelegramError:
        logger.exception("Failed to refresh lobby message")


async def close_lobby_after_timeout(application: Application, chat_id: int, lobby_id: str) -> None:
    while True:
        chat_data = application.chat_data.get(chat_id)
        if not chat_data:
            return

        lobby = chat_data.get("lobby")
        if not isinstance(lobby, LobbyState) or lobby.lobby_id != lobby_id or lobby.is_closed:
            return

        seconds_left = lobby.deadline_ts - time.monotonic()
        if seconds_left <= 0:
            break
        await asyncio.sleep(min(seconds_left, 1.0))

    await finalize_lobby(application, chat_id, lobby_id)


async def probe_dm(application: Application, user_id: int) -> bool:
    try:
        await application.bot.send_message(
            chat_id=user_id,
            text="Игра скоро начнется. Если видишь это сообщение, роли придут сюда.",
        )
        return True
    except Forbidden:
        return False
    except TelegramError:
        logger.exception("Failed to probe DM for user_id=%s", user_id)
        return False


def format_unreachable_message(username: str, users: list[tuple[int, str]]) -> str:
    lines = [
        "Не могу написать в личку этим игрокам.",
        f"У них есть {UNREACHABLE_WAIT_SECONDS} секунд, чтобы открыть бота:",
        "",
    ]
    for user_id, name in users:
        safe_name = html.escape(name)
        link = deep_link(username, user_id)
        lines.append(f"- <a href=\"{link}\">{safe_name}</a>")
    lines.append("")
    lines.append("Если после ожидания у бота все еще нет доступа к ЛС, игра начнется без них.")
    return "\n".join(lines)


async def send_roles(
    application: Application, players: list[tuple[int, str]], topic: str, imposter_id: int
) -> list[tuple[int, str]]:
    undelivered: list[tuple[int, str]] = []
    for user_id, name in players:
        if user_id == imposter_id:
            role_text = (
                "Твоя роль: IMPOSTER.\n"
                "Темы у тебя нет. Попробуй вычислить ее по описаниям других игроков."
            )
        else:
            role_text = f"Твоя тема: {topic}\nТвоя роль: обычный игрок."

        try:
            await application.bot.send_message(chat_id=user_id, text=role_text)
        except Forbidden:
            undelivered.append((user_id, name))
        except TelegramError:
            logger.exception("Failed to send role to user_id=%s", user_id)
            undelivered.append((user_id, name))
    return undelivered


async def finalize_lobby(application: Application, chat_id: int, lobby_id: str) -> None:
    chat_data = application.chat_data.get(chat_id)
    if not chat_data:
        return

    lobby = chat_data.get("lobby")
    if not isinstance(lobby, LobbyState) or lobby.lobby_id != lobby_id or lobby.is_closed:
        return

    lobby.is_closed = True
    players = list(lobby.players.items())
    if len(players) < MIN_PLAYERS:
        await application.bot.send_message(
            chat_id=chat_id,
            text=(
                f"Набор завершен: игроков недостаточно ({len(players)}/{MIN_PLAYERS}).\n"
                "Запустите /newgame заново."
            ),
        )
        chat_data.pop("lobby", None)
        return

    dm_ready: list[tuple[int, str]] = []
    unreachable: list[tuple[int, str]] = []
    for user_id, name in players:
        if await probe_dm(application, user_id):
            dm_ready.append((user_id, name))
        else:
            unreachable.append((user_id, name))

    if unreachable:
        bot_username = await get_bot_username(application)
        if bot_username:
            await application.bot.send_message(
                chat_id=chat_id,
                text=format_unreachable_message(bot_username, unreachable),
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        else:
            names = "\n".join(f"- {name}" for _, name in unreachable)
            await application.bot.send_message(
                chat_id=chat_id,
                text=(
                    "Не могу написать в личку этим игрокам:\n"
                    f"{names}\n\n"
                    f"Жду {UNREACHABLE_WAIT_SECONDS} секунд, потом игра начнется без недоступных."
                ),
            )

        await asyncio.sleep(UNREACHABLE_WAIT_SECONDS)

        new_ready: list[tuple[int, str]] = []
        remaining_unreachable: list[tuple[int, str]] = []
        for user_id, name in unreachable:
            if await probe_dm(application, user_id):
                new_ready.append((user_id, name))
            else:
                remaining_unreachable.append((user_id, name))
        dm_ready.extend(new_ready)
        unreachable = remaining_unreachable

        if unreachable:
            names = "\n".join(f"- {name}" for _, name in unreachable)
            await application.bot.send_message(
                chat_id=chat_id,
                text=(
                    "Время ожидания вышло. Эти игроки остаются вне игры:\n"
                    f"{names}"
                ),
            )

    if len(dm_ready) < MIN_PLAYERS:
        await application.bot.send_message(
            chat_id=chat_id,
            text=(
                f"После проверки личных сообщений игроков недостаточно ({len(dm_ready)}/{MIN_PLAYERS}).\n"
                "Запустите /newgame заново."
            ),
        )
        chat_data.pop("lobby", None)
        return

    random.shuffle(dm_ready)
    topic = random.choice(TOPICS)
    imposter_id = random.choice(dm_ready)[0]
    undelivered_after_start = await send_roles(application, dm_ready, topic, imposter_id)

    undelivered_ids = {user_id for user_id, _ in undelivered_after_start}
    active_players = [(uid, name) for uid, name in dm_ready if uid not in undelivered_ids]
    if len(active_players) < MIN_PLAYERS:
        await application.bot.send_message(
            chat_id=chat_id,
            text=(
                f"Не удалось доставить роли достаточному числу игроков ({len(active_players)}/{MIN_PLAYERS}).\n"
                "Запустите /newgame заново."
            ),
        )
        chat_data.pop("lobby", None)
        return

    turn_order = "\n".join(f"{idx}. {name}" for idx, (_, name) in enumerate(active_players, start=1))
    result_text = "Набор завершен. Роли отправлены в личные сообщения.\n\nПорядок круга:\n" + turn_order
    if undelivered_after_start:
        missing = "\n".join(f"- {name}" for _, name in undelivered_after_start)
        result_text += f"\n\nИгра идет без этих игроков (роль не доставлена):\n{missing}"

    result_text += "\n\nДля новой игры используйте /newgame."
    await application.bot.send_message(chat_id=chat_id, text=result_text)
    chat_data.pop("lobby", None)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Команды:\n"
        "/start - инструкция\n"
        "/newgame - новая игра в группе\n"
        "/help - список команд"
    )


async def post_init(application: Application) -> None:
    await application.bot.set_my_commands(
        [
            BotCommand("newgame", "Запустить новую игру в группе"),
            BotCommand("help", "Список команд"),
        ]
    )
    await get_bot_username(application)


def main() -> None:
    token = os.getenv("BOT_TOKEN")
    if not token:
        raise RuntimeError("Не найден BOT_TOKEN. Установите токен в переменную окружения.")

    # Python 3.14 no longer creates a default loop for the main thread.
    asyncio.set_event_loop(asyncio.new_event_loop())

    app = Application.builder().token(token).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("newgame", new_game))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CallbackQueryHandler(on_join, pattern=f"^{JOIN_CALLBACK}$"))
    app.add_handler(CallbackQueryHandler(on_extend_lobby, pattern=f"^{EXTEND_CALLBACK}$"))
    app.add_handler(CallbackQueryHandler(on_start_now, pattern=f"^{START_NOW_CALLBACK}$"))

    logger.info("Bot started")
    app.run_polling()


if __name__ == "__main__":
    main()
