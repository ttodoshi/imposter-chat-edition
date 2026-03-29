import asyncio
import logging
import os
import random
from dataclasses import dataclass
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

logging.basicConfig(
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

TOPICS_FILE = Path(__file__).with_name("topics.txt")


def load_topics(path: Path) -> list[str]:
    if not path.exists():
        raise RuntimeError(f"Не найден файл с темами: {path}")

    topics = [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not topics:
        raise RuntimeError(f"Файл с темами пустой: {path}")

    return topics


TOPICS = load_topics(TOPICS_FILE)

MIN_PLAYERS = 3
MAX_PLAYERS = 12


@dataclass
class GameState:
    players_count: int
    imposter_indices: set[int]
    topic: str
    current_player: int = 1


def count_keyboard() -> InlineKeyboardMarkup:
    buttons = []
    row = []
    for count in range(MIN_PLAYERS, MAX_PLAYERS + 1):
        row.append(InlineKeyboardButton(str(count), callback_data=f"players:{count}"))
        if len(row) == 5:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    return InlineKeyboardMarkup(buttons)


def reveal_keyboard(player_number: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"Показать роль игрока {player_number}",
                    callback_data="reveal",
                )
            ]
        ]
    )


def next_player_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("Скрыть и передать дальше", callback_data="next")]]
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (
        "Это бот для офлайн-игры Imposter по языкам программирования.\n\n"
        "Как играть:\n"
        "1) Выбери количество игроков.\n"
        "2) Передавайте один телефон по кругу.\n"
        "3) Каждый нажимает кнопку, смотрит свою роль и передает дальше.\n\n"
        "У всех будет один и тот же язык/технология, кроме одного Imposter."
    )
    await update.message.reply_text(text)
    await new_game(update, context)


async def new_game(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.chat_data.pop("game", None)
    message = (
        "Выбери количество игроков "
        f"({MIN_PLAYERS}-{MAX_PLAYERS}):"
    )

    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.message.reply_text(
            message, reply_markup=count_keyboard()
        )
    else:
        await update.message.reply_text(message, reply_markup=count_keyboard())


async def on_players_selected(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    players_count = int(query.data.split(":")[1])
    imposter_count = random.choices([1, 2, 3], weights=[60, 30, 10], k=1)[0]
    state = GameState(
        players_count=players_count,
        imposter_indices=set(random.sample(range(1, players_count + 1), k=imposter_count)),
        topic=random.choice(TOPICS),
    )
    context.chat_data["game"] = state

    await query.message.reply_text(
        f"Игра создана: {players_count} игроков.\n\n"
        "Передайте телефон игроку 1 и нажмите кнопку ниже.",
        reply_markup=reveal_keyboard(1),
    )


def get_game(context: ContextTypes.DEFAULT_TYPE) -> GameState | None:
    game = context.chat_data.get("game")
    if isinstance(game, GameState):
        return game
    return None


async def on_reveal(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    game = get_game(context)
    if not game:
        await query.answer("Игра не запущена. Нажми /newgame.", show_alert=True)
        return

    player = game.current_player
    if player in game.imposter_indices:
        role_text = "Ты IMPOSTER.\nТема не показывается."
    else:
        role_text = f"Твоя тема: {game.topic}"

    # Показываем роль только во всплывающем окне:
    # текст не сохраняется в истории чата, следующий игрок его не увидит.
    await query.answer(role_text, show_alert=True)
    await query.edit_message_text(
        "Роль показана.\nПередайте телефон дальше.",
        reply_markup=next_player_keyboard(),
    )


async def on_next(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    game = get_game(context)
    if not game:
        await query.message.reply_text("Игра не запущена. Нажми /newgame.")
        return

    game.current_player += 1

    if game.current_player > game.players_count:
        context.chat_data.pop("game", None)
        await query.edit_message_text(
            "Все роли выданы.\n"
            "Начинайте обсуждение и ищите импостера.\n\n"
            "Для новой игры нажми /newgame."
        )
        return

    await query.edit_message_text(
        f"Передайте телефон игроку {game.current_player} и нажмите кнопку.",
        reply_markup=reveal_keyboard(game.current_player),
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text("Команды: /start, /newgame, /help")


def main() -> None:
    token = os.getenv("BOT_TOKEN")
    if not token:
        raise RuntimeError("Не найден BOT_TOKEN. Установи токен в переменную окружения.")

    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("newgame", new_game))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CallbackQueryHandler(on_players_selected, pattern=r"^players:\d+$"))
    app.add_handler(CallbackQueryHandler(on_reveal, pattern=r"^reveal$"))
    app.add_handler(CallbackQueryHandler(on_next, pattern=r"^next$"))

    # Python 3.14 no longer creates a default loop for the main thread.
    asyncio.set_event_loop(asyncio.new_event_loop())

    logger.info("Bot started")
    app.run_polling()


if __name__ == "__main__":
    main()
