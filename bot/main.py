"""Telegram-бот семейного бюджета: голосовое/текст → Gemini → Google-таблица.

Без тяжёлых фреймворков: Telegram и Gemini — прямые HTTP-запросы через aiohttp (~40 МБ памяти).
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import secrets
import time
from datetime import date, datetime
from urllib.parse import quote

import aiohttp

from .config import Config
from .parser import EXPENSE_CATEGORIES, INCOME_CATEGORIES, GeminiParser, ParseError
from .sheets import Sheet, SheetError
from .storage import Batch, Storage
from .texts import batch_text, escape, month_bounds, shift_month, stats_text
from .tg import Telegram, TelegramError, inline

log = logging.getLogger("budget-bot")

BTN_APP = "📊 Бюджет"
BTN_STATS = "📊 Статистика"  # старая кнопка, оставлена для совместимости
BTN_TABLE = "📋 Таблица"
TOKEN_DAYS = 180
MAX_VOICE_SECONDS = 300
CLOSED = "🔒 Это закрытый семейный бот. Попроси владельца прислать приглашение."

HELP = (
    "Просто отправь голосовое или напиши текстом, например:\n"
    "• <i>«Продукты 3400 и такси 450»</i>\n"
    "• <i>«Вчера заправился на 50 долларов»</i>\n"
    "• <i>«Пришла зарплата 2000»</i>\n\n"
    "Я сам разберу сумму, категорию и дату и запишу в таблицу.\n\n"
    "Команды:\n"
    "📊 Бюджет (кнопка внизу) — графики, категории, все записи\n"
    "/stat — короткая сводка за месяц прямо в чат\n"
    "/table — открыть таблицу\n"
    "/undo — отменить последнюю запись\n"
    "/name Имя — как подписывать тебя в таблице\n"
    "/invite — пригласить жену/мужа (только владелец)"
)

COMMANDS = [
    ("app", "Открыть бюджет"),
    ("stat", "Сводка за месяц в чат"),
    ("table", "Открыть таблицу"),
    ("undo", "Отменить последнюю запись"),
    ("name", "Как подписывать меня в таблице"),
    ("invite", "Пригласить жену/мужа"),
    ("help", "Как пользоваться"),
]

def webapp_link(user_id: int) -> str:
    """Ссылка на мини-приложение с личным токеном: подпись HMAC секретом таблицы, срок 180 дней."""
    exp = int(time.time()) + TOKEN_DAYS * 86400
    payload = f"{user_id}.{exp}"
    sig = hmac.new(app.cfg.sheet_secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{app.cfg.webapp_url}#api={quote(app.cfg.sheet_url, safe='')}&t={payload}.{sig}"


def menu(user_id: int) -> dict:
    return {
        "keyboard": [[{"text": BTN_APP, "web_app": {"url": webapp_link(user_id)}}, {"text": BTN_TABLE}]],
        "resize_keyboard": True,
        "is_persistent": True,
        "input_field_placeholder": "Голосовое или текст: «кофе 5»",
    }


async def set_menu_button(chat: int, user_id: int) -> None:
    try:
        await app.tg.call("setChatMenuButton", chat_id=chat, menu_button={
            "type": "web_app", "text": "Бюджет", "web_app": {"url": webapp_link(user_id)}})
    except TelegramError as e:
        log.warning("setChatMenuButton: %s", e)


class App:
    cfg: Config
    storage: Storage
    sheet: Sheet
    parser: GeminiParser
    tg: Telegram
    username: str = ""


app = App()


def today() -> date:
    return datetime.now(app.cfg.tz).date()


def new_row_id() -> str:
    return secrets.token_hex(5)


def user_name(user: dict) -> str:
    return user.get("first_name") or user.get("username") or str(user["id"])


# ---------- маршрутизация ----------

async def handle_update(upd: dict) -> None:
    if "message" in upd:
        await on_message(upd["message"])
    elif "callback_query" in upd:
        await on_callback(upd["callback_query"])


async def on_message(msg: dict) -> None:
    user = msg.get("from")
    if not user or user.get("is_bot"):
        return
    chat = msg["chat"]["id"]
    text = (msg.get("text") or "").strip()

    if text.startswith("/"):
        cmd, _, args = text.partition(" ")
        cmd = cmd[1:].split("@")[0].lower()
        if cmd == "start":
            await cmd_start(chat, user, args.strip())
            return
        if not await allowed(chat, user):
            return
        handler = {"app": cmd_app, "help": cmd_help, "invite": cmd_invite, "name": cmd_name, "table": cmd_table,
                   "stat": cmd_stat, "undo": cmd_undo}.get(cmd)
        if handler:
            await handler(chat, user, args.strip())
        return

    if not await allowed(chat, user):
        return
    if text in (BTN_STATS, BTN_APP):
        await cmd_app(chat, user, "")
    elif text == BTN_TABLE:
        await cmd_table(chat, user, "")
    elif msg.get("voice") or msg.get("audio") or msg.get("video_note"):
        await on_voice(msg)
    elif text:
        status = await app.tg.send(chat, "✍️ Разбираю…", reply_to=msg["message_id"])
        await record(user, chat, status["message_id"], text=text)
    else:
        await app.tg.send(chat, "Пришли голосовое или текст — фото и прочее я не понимаю.")


async def allowed(chat: int, user: dict) -> bool:
    if app.storage.is_allowed(user["id"]):
        return True
    await app.tg.send(chat, CLOSED)
    return False


# ---------- команды ----------

async def cmd_start(chat: int, user: dict, payload: str) -> None:
    name = user_name(user)
    if app.storage.claim_owner(user["id"], name):
        await set_menu_button(chat, user["id"])
        await app.tg.send(chat, f"👋 Привет, {escape(name)}! Ты владелец бота.\n\n"
                                "Чтобы подключить жену/мужа — отправь /invite и перешли ссылку.\n\n" + HELP,
                          reply_markup=menu(user["id"]))
        return
    if app.storage.is_allowed(user["id"]):
        await set_menu_button(chat, user["id"])
        await app.tg.send(chat, f"👋 С возвращением, {escape(name)}!\n\n" + HELP, reply_markup=menu(user["id"]))
        return
    if payload and app.storage.use_invite(payload, user["id"]):
        app.storage.add_user(user["id"], name, "member")
        await set_menu_button(chat, user["id"])
        await app.tg.send(chat, f"👋 Привет, {escape(name)}! Доступ открыт.\n\n" + HELP, reply_markup=menu(user["id"]))
        for uid, _, role in app.storage.users():
            if role == "owner":
                try:
                    await app.tg.send(uid, f"✅ {escape(name)} подключился(-ась) к боту.")
                except TelegramError:
                    pass
        return
    await app.tg.send(chat, CLOSED)


async def cmd_app(chat: int, user: dict, args: str) -> None:
    await set_menu_button(chat, user["id"])
    await app.tg.send(chat, "Бюджет за месяц — графики, категории и все записи:",
                      reply_markup={"inline_keyboard": [[{"text": "📊 Открыть бюджет",
                                                          "web_app": {"url": webapp_link(user["id"])}}]]})
    await app.tg.send(chat, "Кнопка «📊 Бюджет» теперь внизу, рядом с полем ввода.", reply_markup=menu(user["id"]))


async def cmd_help(chat: int, user: dict, args: str) -> None:
    await app.tg.send(chat, HELP, reply_markup=menu(user["id"]))


async def cmd_invite(chat: int, user: dict, args: str) -> None:
    if not app.storage.is_owner(user["id"]):
        await app.tg.send(chat, "Приглашать может только владелец бота.")
        return
    code = app.storage.create_invite(user["id"])
    await app.tg.send(chat, "Перешли эту ссылку жене/мужу — по ней откроется бот с доступом:\n\n"
                            f"https://t.me/{app.username}?start={code}\n\n"
                            "Ссылка одноразовая, действует 7 дней.")


async def cmd_name(chat: int, user: dict, args: str) -> None:
    name = args[:40]
    if not name:
        current = app.storage.user_name(user["id"])
        await app.tg.send(chat, f"Сейчас в таблице ты — <b>{escape(current or '?')}</b>.\nИзменить: /name Илья")
        return
    app.storage.set_name(user["id"], name)
    await app.tg.send(chat, f"Готово, новые записи будут подписаны: <b>{escape(name)}</b>")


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


async def cmd_table(chat: int, user: dict, args: str) -> None:
    url = await sheet_url()
    if not url:
        await app.tg.send(chat, "😵 Не достучался до таблицы. Попробуй позже.")
        return
    await app.tg.send(chat, "Ваша таблица:", reply_markup=inline([[("📋 Открыть таблицу", url)]]))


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


def stats_kb(ym: str) -> dict:
    prev_ym, next_ym = shift_month(ym, -1), shift_month(ym, 1)
    row = [(f"◀️ {prev_ym}", f"s:{prev_ym}")]
    if next_ym <= today().strftime("%Y-%m"):
        row.append((f"{next_ym} ▶️", f"s:{next_ym}"))
    return inline([row])


async def build_stats(ym: str) -> str:
    start, end = month_bounds(ym)
    rows = await app.sheet.list(start, end)
    return stats_text([row_to_stat(r) for r in rows], ym)


async def cmd_stat(chat: int, user: dict, args: str) -> None:
    ym = today().strftime("%Y-%m")
    try:
        text = await build_stats(ym)
    except SheetError as e:
        await app.tg.send(chat, f"😵 Не смог прочитать таблицу: {escape(str(e))}")
        return
    await app.tg.send(chat, text, reply_markup=stats_kb(ym))


async def undo_batch(batch: Batch) -> None:
    await app.sheet.delete([op["id"] for op in batch.ops])
    app.storage.mark_undone(batch.batch_id)


async def cmd_undo(chat: int, user: dict, args: str) -> None:
    batch = app.storage.last_batch(user["id"])
    if not batch:
        await app.tg.send(chat, "Нечего отменять.")
        return
    try:
        await undo_batch(batch)
    except SheetError as e:
        await app.tg.send(chat, f"😵 Таблица не ответила: {escape(str(e))}")
        return
    await app.tg.send(chat, batch_text(batch.ops, "", today(), undone=True))


# ---------- запись операций ----------

def batch_kb(batch_id: str, n: int) -> dict:
    return inline([[("❌ Отменить", f"u:{batch_id}"),
                    ("✏️ Исправить", f"e:{batch_id}" if n > 1 else f"p:{batch_id}:0")]])


def pick_op_kb(batch: Batch) -> dict:
    nums = [(str(i + 1), f"p:{batch.batch_id}:{i}") for i in range(len(batch.ops))]
    rows = [nums[i:i + 5] for i in range(0, len(nums), 5)]
    rows.append([("↩️ Назад", f"b:{batch.batch_id}")])
    return inline(rows)


def category_kb(batch: Batch, idx: int) -> dict:
    op = batch.ops[idx]
    cats = EXPENSE_CATEGORIES if op["type"] == "expense" else INCOME_CATEGORIES
    buttons = [(("• " if c == op["category"] else "") + c, f"c:{batch.batch_id}:{idx}:{i}")
               for i, c in enumerate(cats)]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    other = "🟢 Это доход" if op["type"] == "expense" else "🔻 Это расход"
    rows.append([(other, f"t:{batch.batch_id}:{idx}"), ("↩️ Назад", f"b:{batch.batch_id}")])
    return inline(rows)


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


async def record(user: dict, chat: int, status_id: int, **kw) -> None:
    try:
        await _record(user, chat, status_id, **kw)
    except Exception:
        log.exception("record failed")
        await app.tg.edit(chat, status_id, "😵 Что-то пошло не так. Попробуй ещё раз через минуту.")


async def _record(user: dict, chat: int, status_id: int, *, text: str | None = None,
                  audio: bytes | None = None, mime_type: str = "audio/ogg") -> None:
    d = today()
    try:
        result = await app.parser.parse(d, text=text, audio=audio, mime_type=mime_type)
    except ParseError as e:
        log.warning("parse failed: %s", e)
        await app.tg.edit(chat, status_id, "😵 Gemini сейчас не ответил (лимит или сбой). Попробуй через минуту.")
        return
    transcript = result.transcript or (text or "")
    if not result.operations:
        msg = "🤷 Не нашёл тут трат или доходов."
        if result.note:
            msg += f"\n{escape(result.note)}"
        if transcript:
            msg += f"\n\n🗣 <i>«{escape(transcript[:300])}»</i>"
        await app.tg.edit(chat, status_id, msg)
        return
    who = app.storage.user_name(user["id"]) or user_name(user)
    ops = [op.to_dict() | {"id": new_row_id(), "who": who, "text": transcript} for op in result.operations]
    try:
        await app.sheet.append([sheet_row(op) for op in ops])
    except SheetError as e:
        log.error("append failed: %s", e)
        await app.tg.edit(chat, status_id,
                          f"😵 Разобрал, но не смог записать в таблицу: {escape(str(e))}\nПопробуй ещё раз.")
        return
    batch_id = app.storage.save_batch(user["id"], ops)
    out = batch_text(ops, transcript, d)
    if result.note:
        out += f"\n⚠️ {escape(result.note)}"
    await app.tg.edit(chat, status_id, out, reply_markup=batch_kb(batch_id, len(ops)))


async def on_voice(msg: dict) -> None:
    chat = msg["chat"]["id"]
    media = msg.get("voice") or msg.get("audio") or msg.get("video_note")
    if (media.get("duration") or 0) > MAX_VOICE_SECONDS:
        await app.tg.send(chat, "Слишком длинное голосовое — давай до 5 минут.", reply_to=msg["message_id"])
        return
    if msg.get("voice"):
        mime = "audio/ogg"
    elif msg.get("video_note"):
        mime = "video/mp4"
    else:
        mime = media.get("mime_type") or "audio/mpeg"
    status = await app.tg.send(chat, "🎧 Слушаю…", reply_to=msg["message_id"])
    try:
        audio = await app.tg.download(media["file_id"])
    except (TelegramError, aiohttp.ClientError, asyncio.TimeoutError) as e:
        log.warning("download: %s", e)
        await app.tg.edit(chat, status["message_id"], "😵 Не смог скачать голосовое. Пришли ещё раз.")
        return
    await record(msg["from"], chat, status["message_id"], audio=audio, mime_type=mime)


# ---------- кнопки ----------

async def on_callback(cq: dict) -> None:
    data = cq.get("data") or ""
    user = cq["from"]
    msg = cq.get("message") or {}
    chat, mid = (msg.get("chat") or {}).get("id"), msg.get("message_id")
    if not app.storage.is_allowed(user["id"]):
        await app.tg.answer(cq["id"], "Нет доступа", alert=True)
        return
    kind, _, rest = data.partition(":")

    if kind == "s":
        try:
            text = await build_stats(rest)
        except SheetError as e:
            await app.tg.answer(cq["id"], f"Таблица не ответила: {e}"[:190], alert=True)
            return
        await app.tg.edit(chat, mid, text, reply_markup=stats_kb(rest))
        await app.tg.answer(cq["id"])
        return

    parts = rest.split(":")
    batch = app.storage.get_batch(parts[0])
    if batch is None or batch.undone:
        await app.tg.answer(cq["id"], "Эта запись уже отменена.", alert=True)
        return
    transcript = batch.ops[0].get("text", "") if batch.ops else ""

    if kind == "u":
        try:
            await undo_batch(batch)
        except SheetError as e:
            await app.tg.answer(cq["id"], f"Таблица не ответила: {e}"[:190], alert=True)
            return
        await app.tg.edit(chat, mid, batch_text(batch.ops, transcript, today(), undone=True))
        await app.tg.answer(cq["id"], "Отменено")
    elif kind == "b":
        await app.tg.edit_markup(chat, mid, batch_kb(batch.batch_id, len(batch.ops)))
        await app.tg.answer(cq["id"])
    elif kind == "e":
        await app.tg.edit_markup(chat, mid, pick_op_kb(batch))
        await app.tg.answer(cq["id"], "Какую операцию исправить?")
    elif kind == "p":
        await app.tg.edit_markup(chat, mid, category_kb(batch, int(parts[1])))
        await app.tg.answer(cq["id"], "Выбери категорию")
    elif kind == "c":
        idx, cat = int(parts[1]), int(parts[2])
        cats = EXPENSE_CATEGORIES if batch.ops[idx]["type"] == "expense" else INCOME_CATEGORIES
        await apply_change(cq, chat, mid, batch, idx, {"category": cats[cat]}, back=True)
    elif kind == "t":
        idx = int(parts[1])
        new_type = "income" if batch.ops[idx]["type"] == "expense" else "expense"
        new_cat = (INCOME_CATEGORIES if new_type == "income" else EXPENSE_CATEGORIES)[-1]
        await apply_change(cq, chat, mid, batch, idx, {"type": new_type, "category": new_cat}, back=False)
    else:
        await app.tg.answer(cq["id"])


async def apply_change(cq: dict, chat: int, mid: int, batch: Batch, idx: int, changes: dict, back: bool) -> None:
    op = batch.ops[idx]
    fields = {}
    if "type" in changes:
        fields["type"] = "Доход" if changes["type"] == "income" else "Расход"
    if "category" in changes:
        fields["category"] = changes["category"]
    try:
        await app.sheet.update(op["id"], fields)
    except SheetError as e:
        await app.tg.answer(cq["id"], f"Таблица не ответила: {e}"[:190], alert=True)
        return
    op.update(changes)
    app.storage.update_batch_ops(batch.batch_id, batch.ops)
    kb = batch_kb(batch.batch_id, len(batch.ops)) if back else category_kb(batch, idx)
    await app.tg.edit(chat, mid, batch_text(batch.ops, batch.ops[0].get("text", ""), today()), reply_markup=kb)
    await app.tg.answer(cq["id"], "Исправил")


# ---------- запуск ----------

async def safe_handle(upd: dict) -> None:
    try:
        await handle_update(upd)
    except Exception:  # одна сломанная команда не должна ронять бота
        log.exception("Ошибка при обработке %s", upd.get("update_id"))


async def poll() -> None:
    offset: int | None = None
    tasks: set[asyncio.Task] = set()
    while True:
        try:
            updates = await app.tg.get_updates(offset)
        except (TelegramError, aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            log.warning("getUpdates: %s", e)
            await asyncio.sleep(3)
            continue
        for upd in updates:
            offset = upd["update_id"] + 1
            t = asyncio.create_task(safe_handle(upd))
            tasks.add(t)
            t.add_done_callback(tasks.discard)


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    app.cfg = Config.from_env()
    app.storage = Storage(app.cfg.db_path)
    app.sheet = Sheet(app.cfg.sheet_url, app.cfg.sheet_secret)
    app.parser = GeminiParser(app.cfg.gemini_api_key, app.cfg.gemini_models, app.cfg.currency)
    app.tg = Telegram(app.cfg.bot_token)

    me = await app.tg.get_me()
    app.username = me.get("username", "")
    try:
        info = await app.sheet.info()
        app.storage.set("sheet_url", info.get("url", ""))
        log.info("Таблица на связи: %s", info.get("name"))
    except SheetError as e:
        log.warning("Таблица пока не отвечает: %s", e)
    await app.parser.models()
    await app.tg.set_commands(COMMANDS)
    log.info("Бот @%s запущен", app.username)
    try:
        await poll()
    finally:
        await app.sheet.close()
        await app.parser.close()
        await app.tg.close()


if __name__ == "__main__":
    asyncio.run(main())
