"""Сквозной прогон бота против локального HTTP-сервера, изображающего Telegram, Gemini и скрипт таблицы."""
import asyncio
import json
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from aiohttp import web

from bot import main as m
from bot.parser import GeminiParser
from bot.sheets import Sheet
from bot.storage import Storage
from bot.tg import Telegram

OWNER = {"id": 1, "first_name": "Илья", "is_bot": False}
WIFE = {"id": 2, "first_name": "Аня", "is_bot": False}


class Fake:
    """Состояние поддельных сервисов."""

    def __init__(self):
        self.sent = []          # (method, params) в Telegram
        self.msg_id = 100
        self.rows = {}          # «таблица»
        self.gemini_calls = []
        self.gemini_mode = "ok"
        self.secret = None
        self.last = None


def make_server(f: Fake) -> web.Application:
    async def tg(request):
        method = request.match_info["method"]
        params = await request.json() if request.can_read_body else {}
        f.sent.append((method, params))
        if method == "getMe":
            return web.json_response({"ok": True, "result": {"id": 9, "username": "family_test_bot"}})
        if method == "getFile":
            return web.json_response({"ok": True, "result": {"file_path": "voice/1.oga"}})
        if method in ("sendMessage",):
            f.msg_id += 1
            return web.json_response({"ok": True, "result": {"message_id": f.msg_id}})
        if method == "editMessageReplyMarkup" and params.get("message_id") == 404:
            return web.json_response({"ok": False, "error_code": 400,
                                      "description": "Bad Request: message is not modified"})
        return web.json_response({"ok": True, "result": True})

    async def tg_file(request):
        return web.Response(body=b"OggS-fake-audio")

    async def gemini_models(request):
        assert request.headers["x-goog-api-key"] == "KEY"
        return web.json_response({"models": [
            {"name": "models/gemini-3.8-flash", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemini-3.5-flash", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/text-embedding", "supportedGenerationMethods": ["embedContent"]},
        ]})

    async def gemini_generate(request):
        model = request.match_info["model"]
        body = await request.json()
        f.gemini_calls.append((model, "responseSchema" in body["generationConfig"], body))
        if f.gemini_mode == "badkey":
            return web.json_response({"error": {"code": 400, "message": "API key not valid.",
                                                "status": "INVALID_ARGUMENT"}}, status=400)
        if model == "gemini-3.8-flash":  # первая модель «упёрлась в лимит»
            return web.json_response({"error": {"code": 429, "message": "quota"}}, status=429)
        if "responseSchema" in body["generationConfig"] and f.gemini_mode == "noschema":
            return web.json_response({"error": {"code": 400, "message": "Invalid schema"}}, status=400)
        result = {"transcript": "продукты 3400 и такси 450", "note": "", "operations": [
            {"type": "expense", "amount": 3400, "currency": "THB", "category": "Продукты",
             "comment": "Лента", "date": "2026-12-17"},
            {"type": "expense", "amount": 450, "currency": "THB", "category": "Продукты",
             "comment": "такси", "date": "2026-12-17"},
        ]}
        return web.json_response({"candidates": [{"content": {"parts": [
            {"text": json.dumps(result, ensure_ascii=False)}]}}]})

    async def script_post(request):
        # Как Apps Script: POST отвечает редиректом 302, результат забирается GET-ом.
        req = await request.json()
        if f.secret is None:
            f.secret = req["secret"]
        if req["secret"] != f.secret:
            out = {"ok": False, "error": "forbidden"}
        elif req["action"] == "info":
            out = {"ok": True, "url": "https://docs.google.com/spreadsheets/d/T", "name": "Бюджет"}
        elif req["action"] == "append":
            for r in req["rows"]:
                f.rows[r["id"]] = r
            out = {"ok": True, "added": len(req["rows"])}
        elif req["action"] == "delete":
            out = {"ok": True, "deleted": sum(1 for i in req["ids"] if f.rows.pop(i, None))}
        elif req["action"] == "update":
            f.rows[req["id"]].update(req["fields"])
            out = {"ok": True}
        elif req["action"] == "list":
            out = {"ok": True, "rows": [r for r in f.rows.values() if req["from"] <= r["date"] < req["to"]]}
        else:
            out = {"ok": False, "error": "unknown"}
        f.last = out
        raise web.HTTPFound("/echo")

    async def script_echo(request):
        assert request.method == "GET"
        return web.json_response(f.last)

    a = web.Application()
    a.router.add_post("/bottok/{method}", tg)
    a.router.add_get("/file/bottok/{path:.*}", tg_file)
    a.router.add_get("/gemini/models", gemini_models)
    a.router.add_post("/gemini/models/{model}:generateContent", gemini_generate)
    a.router.add_post("/exec", script_post)
    a.router.add_get("/echo", script_echo)
    return a


def last_text(f: Fake) -> str:
    return [p for meth, p in f.sent if meth in ("sendMessage", "editMessageText")][-1]["text"]


def msg(user, text=None, **extra):
    return {"message": {"message_id": 5, "chat": {"id": user["id"]}, "from": user, "text": text, **extra}}


def cq(user, data, mid=101):
    return {"callback_query": {"id": "q", "from": user, "data": data,
                               "message": {"message_id": mid, "chat": {"id": user["id"]}}}}


def test_bot_end_to_end(tmp_path):
    f = Fake()

    async def run():
        runner = web.AppRunner(make_server(f))
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        base = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"

        m.app.cfg = SimpleNamespace(tz=ZoneInfo("Asia/Bangkok"), sheet_secret="s" * 32,
                                    sheet_url=f"{base}/exec", webapp_url="https://example.github.io/app/")
        m.app.storage = Storage(str(tmp_path / "b.db"))
        m.app.tg = Telegram("tok", base=base)
        m.app.sheet = Sheet(f"{base}/exec", "s" * 32)
        m.app.parser = GeminiParser("KEY", ("gemini-flash-latest",), "THB", base=f"{base}/gemini")
        m.app.username = (await m.app.tg.get_me())["username"]
        try:
            # чужой до установки владельца становится владельцем
            await m.handle_update(msg(OWNER, "/start"))
            assert "Ты владелец" in last_text(f)
            # чужой без приглашения
            await m.handle_update(msg(WIFE, "кофе 5"))
            assert "закрытый" in last_text(f)
            # приглашение
            await m.handle_update(msg(OWNER, "/invite"))
            link = last_text(f).split("\n")[2]
            assert link.startswith("https://t.me/family_test_bot?start=")
            await m.handle_update(msg(WIFE, "/start " + link.split("=", 1)[1]))
            assert any("Аня подключился" in p.get("text", "") for _, p in f.sent)

            # голосовое: скачивание, Gemini (первая модель 429 → вторая), запись в таблицу
            await m.handle_update(msg(WIFE, None, voice={"file_id": "F1", "duration": 4}))
            assert "Записал 2 операции" in last_text(f)
            assert [c[0] for c in f.gemini_calls] == ["gemini-3.8-flash", "gemini-3.5-flash"]
            audio_part = f.gemini_calls[-1][2]["contents"][0]["parts"][0]["inlineData"]
            assert audio_part["mimeType"] == "audio/ogg"
            assert len(f.rows) == 2 and {r["who"] for r in f.rows.values()} == {"Аня"}

            batch = m.app.storage.last_batch(2)
            # исправить вторую: выбрать операцию → категория «Транспорт»
            await m.handle_update(cq(WIFE, f"e:{batch.batch_id}"))
            await m.handle_update(cq(WIFE, f"p:{batch.batch_id}:1"))
            await m.handle_update(cq(WIFE, f"c:{batch.batch_id}:1:{m.EXPENSE_CATEGORIES.index('Транспорт')}"))
            assert f.rows[batch.ops[1]["id"]]["category"] == "Транспорт"
            assert "Транспорт · такси" in last_text(f)
            # первую — в доход
            await m.handle_update(cq(WIFE, f"t:{batch.batch_id}:0"))
            assert f.rows[batch.ops[0]["id"]]["type"] == "Доход"

            # кнопка «Бюджет»: ссылка на мини-приложение с подписанным токеном + кнопка меню
            await m.handle_update(msg(OWNER, m.BTN_APP))
            sends = [p for meth, p in f.sent if meth == "sendMessage"]
            url = sends[-2]["reply_markup"]["inline_keyboard"][0][0]["web_app"]["url"]
            assert url.startswith("https://example.github.io/app/#api=http%3A%2F%2F127.0.0.1")
            token = url.split("&t=")[1]
            uid, exp, sig = token.split(".")
            import hashlib, hmac, time
            assert uid == "1" and int(exp) > time.time() + 170 * 86400
            assert sig == hmac.new(b"s" * 32, f"{uid}.{exp}".encode(), hashlib.sha256).hexdigest()
            assert any(meth == "setChatMenuButton" for meth, _ in f.sent)
            assert sends[-1]["reply_markup"]["keyboard"][0][0]["web_app"]["url"].startswith("https://example")

            # статистика в чат
            await m.handle_update(msg(OWNER, "/stat"))
            assert "Расходы: <b>450 THB</b>" in last_text(f) and "Доходы: <b>3 400 THB</b>" in last_text(f)
            # кнопка таблицы — ссылка
            await m.handle_update(msg(OWNER, "/table"))
            kb = [p for meth, p in f.sent if meth == "sendMessage"][-1]["reply_markup"]
            assert kb["inline_keyboard"][0][0]["url"] == "https://docs.google.com/spreadsheets/d/T"

            # отмена
            await m.handle_update(cq(WIFE, f"u:{batch.batch_id}"))
            assert f.rows == {} and "Отменено" in last_text(f)
            await m.handle_update(cq(WIFE, f"u:{batch.batch_id}"))
            assert f.sent[-1][1]["text"] == "Эта запись уже отменена."

            # модель не приняла схему → повтор без схемы
            f.gemini_mode = "noschema"
            f.gemini_calls.clear()
            await m.handle_update(msg(OWNER, "продукты 3400 и такси 450"))
            assert [(c[0], c[1]) for c in f.gemini_calls] == [
                ("gemini-3.8-flash", True), ("gemini-3.5-flash", True), ("gemini-3.5-flash", False)]
            assert "Записал 2 операции" in last_text(f)

            # неверный ключ — понятная ошибка, без перебора всех моделей
            f.gemini_mode = "badkey"
            f.gemini_calls.clear()
            await m.handle_update(msg(OWNER, "кофе 5"))
            assert len(f.gemini_calls) == 1 and "Gemini сейчас не ответил" in last_text(f)

            # «message is not modified» не роняет бота
            await m.app.tg.edit_markup(1, 404, None)
            # чужой секрет таблицы не пускают
            bad = Sheet(f"{base}/exec", "x" * 32)
            try:
                await bad.info()
                raise AssertionError("должна быть ошибка")
            except Exception as e:
                assert "forbidden" in str(e)
            await bad.close()
        finally:
            await m.app.tg.close()
            await m.app.sheet.close()
            await m.app.parser.close()
            await runner.cleanup()

    asyncio.run(run())
