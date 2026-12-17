"""Telegram-бот семейного бюджета: голосовое/текст → Gemini → Google-таблица."""
from __future__ import annotations

import asyncio
import logging
import secrets
from datetime import date, datetime

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from aiogram.utils.deep_linking import create_start_link

from .config import Config
from .parser import EXPENSE_CATEGORIES, INCOME_CATEGORIES, GeminiParser, ParseError
from .sheets import Sheet, SheetError
from .storage import Batch, Storage
from .texts import batch_text, escape, month_bounds, shift_month, stats_text

log = logging.getLogger("budget-bot")

BTN_STATS = "📊 Статистика"
BTN_TABLE = "📋 Таблица"
MAX_VOICE_SECONDS = 300

HELP = (
    "Просто отправь голосовое или напиши текстом, например:\n"
    "• <i>«Продукты 3400 и такси 450»</i>\n"
    "• <i>«Вчера заправился на 50 долларов»</i>\n"
    "• <i>«Пришла зарплата 2000»</i>\n\n"
    "Я сам разберу сумму, категорию и дату и запишу в таблицу.\n\n"
    "Команды:\n"
    "/stat — расходы и доходы за месяц\n"
    "/table — открыть таблицу\n"
    "/undo — отменить последнюю запись\n"
    "/name Имя — как подписывать тебя в таблице\n"
    "/invite — пригласить жену/мужа (только владелец)"
)

router = Router()


class App:
    """Всё, что нужно обработчикам: настройки, база, таблица, Gemini."""

    cfg: Config
    storage: Storage
    sheet: Sheet
    parser: GeminiParser


app = App()


def menu_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=BTN_STATS), KeyboardButton(text=BTN_TABLE)]],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Голосовое или текст: «кофе 5»",
    )


def today() -> date:
    return datetime.now(app.cfg.tz).date()


def new_row_id() -> str:
    return secrets.token_hex(5)


# ---------- доступ ----------

async def guard(message: Message) -> bool:
    user = message.from_user
    if user and app.storage.is_allowed(user.id):
        return True
    await message.answer("🔒 Это закрытый семейный бот. Попроси владельца прислать приглашение.")
    return False


@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject) -> None:
    user = message.from_user
    if user is None:
        return
    name = user.first_name or user.username or str(user.id)
    if app.storage.claim_owner(user.id, name):
        await message.answer(
            f"👋 Привет, {escape(name)}! Ты владелец бота.\n\n"
            "Чтобы подключить жену/мужа — отправь /invite и перешли ссылку.\n\n" + HELP,
            reply_markup=menu_kb(),
        )
        return
    if app.storage.is_allowed(user.id):
        await message.answer(f"👋 С возвращением, {escape(name)}!\n\n" + HELP, reply_markup=menu_kb())
        return
    if command.args and app.storage.use_invite(command.args.strip(), user.id):
        app.storage.add_user(user.id, name, "member")
        await message.answer(f"👋 Привет, {escape(name)}! Доступ открыт.\n\n" + HELP, reply_markup=menu_kb())
        for uid, _, role in app.storage.users():
            if role == "owner":
                try:
                    await message.bot.send_message(uid, f"✅ {escape(name)} подключился(-ась) к боту.")
                except TelegramBadRequest:
                    pass
        return
    await message.answer("🔒 Это закрытый семейный бот. Попроси владельца прислать приглашение.")


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    if await guard(message):
        await message.answer(HELP, reply_markup=menu_kb())


@router.message(Command("invite"))
async def cmd_invite(message: Message) -> None:
    if not await guard(message):
        return
    if not app.storage.is_owner(message.from_user.id):
        await message.answer("Приглашать может только владелец бота.")
        return
    code = app.storage.create_invite(message.from_user.id)
    link = await create_start_link(message.bot, code)
    await message.answer(
        "Перешли эту ссылку жене/мужу — по ней откроется бот с доступом:\n\n"
        f"{link}\n\nСсылка одноразовая, действует 7 дней."
    )


@router.message(Command("name"))
async def cmd_name(message: Message, command: CommandObject) -> None:
    if not await guard(message):
        return
    name = (command.args or "").strip()[:40]
    if not name:
        current = app.storage.user_name(message.from_user.id)
        await message.answer(f"Сейчас в таблице ты — <b>{escape(current or '?')}</b>.\nИзменить: /name Илья")
        return
    app.storage.set_name(message.from_user.id, name)
    await message.answer(f"Готово, новые записи будут подписаны: <b>{escape(name)}</b>")


# ---------- таблица и статистика ----------

async def sheet_url() -> str | None:
    url = app.storage.get("sheet_url")
    if url:
        return url
    try:
        info = await app.sheet.info()
    except SheetError as e:
        log.warning("info: %s", e)
        return None
    app.storage.set("sheet_url", info.get("url", ""))
    return info.get("url")


@router.message(Command("table"))
@router.message(F.text == BTN_TABLE)
async def cmd_table(message: Message) -> None:
    if not await guard(message):
        return
    url = await sheet_url()
    if not url:
        await message.answer("😵 Не достучался до таблицы. Попробуй позже.")
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📋 Открыть таблицу", url=url)]])
    await message.answer("Ваша таблица:", reply_markup=kb)


def row_to_stat(r: dict) -> dict:
    t = str(r.get("type", "")).strip().lower()
    return {
        "date": r.get("date"),
        "who": r.get("who"),
        "type": "income" if t.startswith("доход") or t == "income" else "expense",
        "amount": r.get("amount"),
        "currency": r.get("currency"),
        "category": r.get("category"),
    }


def stats_kb(ym: str) -> InlineKeyboardMarkup:
    prev_ym, next_ym = shift_month(ym, -1), shift_month(ym, 1)
    row = [InlineKeyboardButton(text=f"◀️ {prev_ym}", callback_data=f"s:{prev_ym}")]
    if next_ym <= today().strftime("%Y-%m"):
        row.append(InlineKeyboardButton(text=f"{next_ym} ▶️", callback_data=f"s:{next_ym}"))
    return InlineKeyboardMarkup(inline_keyboard=[row])


async def build_stats(ym: str) -> str:
    start, end = month_bounds(ym)
    rows = await app.sheet.list(start, end)
    return stats_text([row_to_stat(r) for r in rows], ym)


@router.message(Command("stat"))
@router.message(F.text == BTN_STATS)
async def cmd_stat(message: Message) -> None:
    if not await guard(message):
        return
    ym = today().strftime("%Y-%m")
    try:
        text = await build_stats(ym)
    except SheetError as e:
        await message.answer(f"😵 Не смог прочитать таблицу: {escape(str(e))}")
        return
    await message.answer(text, reply_markup=stats_kb(ym))


@router.callback_query(F.data.startswith("s:"))
async def cb_stats(cq: CallbackQuery) -> None:
    if not app.storage.is_allowed(cq.from_user.id):
        await cq.answer("Нет доступа", show_alert=True)
        return
    ym = cq.data[2:]
    try:
        text = await build_stats(ym)
    except SheetError as e:
        await cq.answer(f"Таблица не ответила: {e}"[:190], show_alert=True)
        return
    try:
        await cq.message.edit_text(text, reply_markup=stats_kb(ym))
    except TelegramBadRequest:
        pass
    await cq.answer()


# ---------- запись операций ----------

def batch_kb(batch_id: str, n: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="❌ Отменить", callback_data=f"u:{batch_id}"),
        InlineKeyboardButton(text="✏️ Исправить", callback_data=f"e:{batch_id}" if n > 1 else f"p:{batch_id}:0"),
    ]])


def pick_op_kb(batch: Batch) -> InlineKeyboardMarkup:
    nums = [InlineKeyboardButton(text=str(i + 1), callback_data=f"p:{batch.batch_id}:{i}")
            for i in range(len(batch.ops))]
    rows = [nums[i:i + 5] for i in range(0, len(nums), 5)]
    rows.append([InlineKeyboardButton(text="↩️ Назад", callback_data=f"b:{batch.batch_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def category_kb(batch: Batch, idx: int) -> InlineKeyboardMarkup:
    op = batch.ops[idx]
    cats = EXPENSE_CATEGORIES if op["type"] == "expense" else INCOME_CATEGORIES
    buttons = [
        InlineKeyboardButton(text=("• " if c == op["category"] else "") + c,
                             callback_data=f"c:{batch.batch_id}:{idx}:{i}")
        for i, c in enumerate(cats)
    ]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    other = "🟢 Это доход" if op["type"] == "expense" else "🔻 Это расход"
    rows.append([
        InlineKeyboardButton(text=other, callback_data=f"t:{batch.batch_id}:{idx}"),
        InlineKeyboardButton(text="↩️ Назад", callback_data=f"b:{batch.batch_id}"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def sheet_row(op: dict) -> dict:
    return {
        "id": op["id"],
        "date": op["date"],
        "month": op["date"][:7],
        "who": op["who"],
        "type": "Доход" if op["type"] == "income" else "Расход",
        "amount": op["amount"],
        "currency": op["currency"],
        "category": op["category"],
        "comment": op["comment"],
        "text": op.get("text", ""),
        "added": datetime.now(app.cfg.tz).strftime("%Y-%m-%d %H:%M"),
    }


async def record(message: Message, status: Message, *, text: str | None = None,
                 audio: bytes | None = None, mime_type: str = "audio/ogg") -> None:
    d = today()
    try:
        result = await app.parser.parse(d, text=text, audio=audio, mime_type=mime_type)
    except ParseError as e:
        log.warning("parse failed: %s", e)
        await status.edit_text("😵 Gemini сейчас не ответил (лимит или сбой). Попробуй через минуту.")
        return
    transcript = result.transcript or (text or "")
    if not result.operations:
        msg = "🤷 Не нашёл тут трат или доходов."
        if result.note:
            msg += f"\n{escape(result.note)}"
        if transcript:
            msg += f"\n\n🗣 <i>«{escape(transcript[:300])}»</i>"
        await status.edit_text(msg)
        return
    who = app.storage.user_name(message.from_user.id) or message.from_user.first_name or "?"
    ops = [op.to_dict() | {"id": new_row_id(), "who": who, "text": transcript} for op in result.operations]
    try:
        await app.sheet.append([sheet_row(op) for op in ops])
    except SheetError as e:
        log.error("append failed: %s", e)
        await status.edit_text(f"😵 Разобрал, но не смог записать в таблицу: {escape(str(e))}\nПопробуй ещё раз.")
        return
    batch_id = app.storage.save_batch(message.from_user.id, ops)
    text_out = batch_text(ops, transcript, d)
    if result.note:
        text_out += f"\n⚠️ {escape(result.note)}"
    await status.edit_text(text_out, reply_markup=batch_kb(batch_id, len(ops)))


@router.message(F.voice | F.audio | F.video_note)
async def on_voice(message: Message) -> None:
    if not await guard(message):
        return
    media = message.voice or message.audio or message.video_note
    if media.duration and media.duration > MAX_VOICE_SECONDS:
        await message.reply("Слишком длинное голосовое — давай до 5 минут.")
        return
    if message.voice:
        mime = "audio/ogg"
    elif message.video_note:
        mime = "video/mp4"
    else:
        mime = message.audio.mime_type or "audio/mpeg"
    status = await message.reply("🎧 Слушаю…")
    buf = await message.bot.download(media)
    await record(message, status, audio=buf.getvalue(), mime_type=mime)


@router.message(F.text & ~F.text.startswith("/"))
async def on_text(message: Message) -> None:
    if not await guard(message):
        return
    status = await message.reply("✍️ Разбираю…")
    await record(message, status, text=message.text)


async def undo_batch(batch: Batch) -> int:
    deleted = await app.sheet.delete([op["id"] for op in batch.ops])
    app.storage.mark_undone(batch.batch_id)
    return deleted


@router.message(Command("undo"))
async def cmd_undo(message: Message) -> None:
    if not await guard(message):
        return
    batch = app.storage.last_batch(message.from_user.id)
    if not batch:
        await message.answer("Нечего отменять.")
        return
    try:
        await undo_batch(batch)
    except SheetError as e:
        await message.answer(f"😵 Таблица не ответила: {escape(str(e))}")
        return
    await message.answer(batch_text(batch.ops, "", today(), undone=True))


async def load_batch(cq: CallbackQuery, batch_id: str) -> Batch | None:
    if not app.storage.is_allowed(cq.from_user.id):
        await cq.answer("Нет доступа", show_alert=True)
        return None
    batch = app.storage.get_batch(batch_id)
    if batch is None or batch.undone:
        await cq.answer("Эта запись уже отменена.", show_alert=True)
        return None
    return batch


def transcript_of(batch: Batch) -> str:
    return batch.ops[0].get("text", "") if batch.ops else ""


@router.callback_query(F.data.startswith("u:"))
async def cb_undo(cq: CallbackQuery) -> None:
    batch = await load_batch(cq, cq.data[2:])
    if not batch:
        return
    try:
        await undo_batch(batch)
    except SheetError as e:
        await cq.answer(f"Таблица не ответила: {e}"[:190], show_alert=True)
        return
    await cq.message.edit_text(batch_text(batch.ops, transcript_of(batch), today(), undone=True))
    await cq.answer("Отменено")


@router.callback_query(F.data.startswith("b:"))
async def cb_back(cq: CallbackQuery) -> None:
    batch = await load_batch(cq, cq.data[2:])
    if not batch:
        return
    await cq.message.edit_reply_markup(reply_markup=batch_kb(batch.batch_id, len(batch.ops)))
    await cq.answer()


@router.callback_query(F.data.startswith("e:"))
async def cb_edit(cq: CallbackQuery) -> None:
    batch = await load_batch(cq, cq.data[2:])
    if not batch:
        return
    await cq.message.edit_reply_markup(reply_markup=pick_op_kb(batch))
    await cq.answer("Какую операцию исправить?")


@router.callback_query(F.data.startswith("p:"))
async def cb_pick(cq: CallbackQuery) -> None:
    _, batch_id, idx = cq.data.split(":")
    batch = await load_batch(cq, batch_id)
    if not batch:
        return
    await cq.message.edit_reply_markup(reply_markup=category_kb(batch, int(idx)))
    await cq.answer("Выбери категорию")


async def apply_change(cq: CallbackQuery, batch: Batch, idx: int, changes: dict, back: bool) -> None:
    op = batch.ops[idx]
    fields = {}
    if "type" in changes:
        fields["type"] = "Доход" if changes["type"] == "income" else "Расход"
    if "category" in changes:
        fields["category"] = changes["category"]
    try:
        await app.sheet.update(op["id"], fields)
    except SheetError as e:
        await cq.answer(f"Таблица не ответила: {e}"[:190], show_alert=True)
        return
    op.update(changes)
    app.storage.update_batch_ops(batch.batch_id, batch.ops)
    kb = batch_kb(batch.batch_id, len(batch.ops)) if back else category_kb(batch, idx)
    try:
        await cq.message.edit_text(batch_text(batch.ops, transcript_of(batch), today()), reply_markup=kb)
    except TelegramBadRequest:
        pass
    await cq.answer("Исправил")


@router.callback_query(F.data.startswith("c:"))
async def cb_category(cq: CallbackQuery) -> None:
    _, batch_id, idx, cat = cq.data.split(":")
    batch = await load_batch(cq, batch_id)
    if not batch:
        return
    idx, cat = int(idx), int(cat)
    cats = EXPENSE_CATEGORIES if batch.ops[idx]["type"] == "expense" else INCOME_CATEGORIES
    await apply_change(cq, batch, idx, {"category": cats[cat]}, back=True)


@router.callback_query(F.data.startswith("t:"))
async def cb_toggle_type(cq: CallbackQuery) -> None:
    _, batch_id, idx = cq.data.split(":")
    batch = await load_batch(cq, batch_id)
    if not batch:
        return
    idx = int(idx)
    new_type = "income" if batch.ops[idx]["type"] == "expense" else "expense"
    new_cat = (INCOME_CATEGORIES if new_type == "income" else EXPENSE_CATEGORIES)[-1]
    await apply_change(cq, batch, idx, {"type": new_type, "category": new_cat}, back=False)


# ---------- запуск ----------

async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    app.cfg = Config.from_env()
    app.storage = Storage(app.cfg.db_path)
    app.sheet = Sheet(app.cfg.sheet_url, app.cfg.sheet_secret)
    app.parser = GeminiParser(app.cfg.gemini_api_key, app.cfg.gemini_models, app.cfg.currency)

    bot = Bot(app.cfg.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)

    try:
        info = await app.sheet.info()
        app.storage.set("sheet_url", info.get("url", ""))
        log.info("Таблица на связи: %s", info.get("name"))
    except SheetError as e:
        log.warning("Таблица пока не отвечает: %s", e)

    await bot.set_my_commands([
        BotCommand(command="stat", description="Расходы и доходы за месяц"),
        BotCommand(command="table", description="Открыть таблицу"),
        BotCommand(command="undo", description="Отменить последнюю запись"),
        BotCommand(command="name", description="Как подписывать меня в таблице"),
        BotCommand(command="invite", description="Пригласить жену/мужа"),
        BotCommand(command="help", description="Как пользоваться"),
    ])
    log.info("Бот запущен")
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await app.sheet.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
