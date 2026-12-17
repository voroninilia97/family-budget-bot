"""Сквозной прогон обработчиков бота с поддельными Telegram, Gemini и таблицей."""
import asyncio
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from bot import main as m
from bot.parser import Operation, ParseResult
from bot.storage import Storage


class FakeMsg:
    def __init__(self, user_id=1, text=None):
        self.from_user = SimpleNamespace(id=user_id, first_name="Илья", username=None)
        self.text = text
        self.sent = []
        self.markup = None

    async def answer(self, text, reply_markup=None):
        self.sent.append(text)
        return self

    async def reply(self, text, reply_markup=None):
        self.sent.append(text)
        return self

    async def edit_text(self, text, reply_markup=None):
        self.sent.append(text)
        self.markup = reply_markup
        return self

    async def edit_reply_markup(self, reply_markup=None):
        self.markup = reply_markup
        return self


class FakeSheet:
    def __init__(self):
        self.rows = {}

    async def append(self, rows):
        for r in rows:
            self.rows[r["id"]] = r

    async def delete(self, ids):
        n = sum(1 for i in ids if self.rows.pop(i, None))
        return n

    async def update(self, row_id, fields):
        self.rows[row_id].update(fields)

    async def list(self, a, b):
        return [r for r in self.rows.values() if a <= r["date"] < b]


class FakeParser:
    async def parse(self, today, **kw):
        return ParseResult(
            transcript="продукты 3400 и такси 450",
            operations=[
                Operation("expense", 3400, "THB", "Продукты", "Лента", today.isoformat()),
                Operation("expense", 450, "THB", "Продукты", "такси", today.isoformat()),
            ],
            note="",
        )


class FakeCQ:
    def __init__(self, data, msg):
        self.data = data
        self.message = msg
        self.from_user = msg.from_user
        self.answers = []

    async def answer(self, text=None, show_alert=False):
        self.answers.append(text)


def test_full_flow(tmp_path):
    m.app.cfg = SimpleNamespace(tz=ZoneInfo("Asia/Bangkok"))
    m.app.storage = Storage(str(tmp_path / "b.db"))
    m.app.storage.claim_owner(1, "Илья")
    m.app.sheet = FakeSheet()
    m.app.parser = FakeParser()

    async def run():
        msg = FakeMsg(text="продукты 3400 и такси 450")
        status = FakeMsg()
        await m.record(msg, status, text=msg.text)
        assert "Записал 2 операции" in status.sent[-1]
        assert len(m.app.sheet.rows) == 2
        assert {r["who"] for r in m.app.sheet.rows.values()} == {"Илья"}
        row = next(iter(m.app.sheet.rows.values()))
        assert row["type"] == "Расход" and row["month"] == row["date"][:7]

        batch = m.app.storage.last_batch(1)
        # исправить вторую операцию: выбрать её, потом категорию «Транспорт»
        await m.cb_edit(FakeCQ(f"e:{batch.batch_id}", status))
        await m.cb_pick(FakeCQ(f"p:{batch.batch_id}:1", status))
        cat_idx = m.EXPENSE_CATEGORIES.index("Транспорт")
        await m.cb_category(FakeCQ(f"c:{batch.batch_id}:1:{cat_idx}", status))
        assert m.app.sheet.rows[batch.ops[1]["id"]]["category"] == "Транспорт"
        assert "Транспорт · такси" in status.sent[-1]

        # превратить первую в доход
        await m.cb_toggle_type(FakeCQ(f"t:{batch.batch_id}:0", status))
        assert m.app.sheet.rows[batch.ops[0]["id"]]["type"] == "Доход"

        # статистика
        text = await m.build_stats(m.today().strftime("%Y-%m"))
        assert "Расходы: <b>450 THB</b>" in text and "Доходы: <b>3 400 THB</b>" in text

        # отмена
        cq = FakeCQ(f"u:{batch.batch_id}", status)
        await m.cb_undo(cq)
        assert m.app.sheet.rows == {}
        assert "Отменено" in status.sent[-1]
        cq2 = FakeCQ(f"u:{batch.batch_id}", status)
        await m.cb_undo(cq2)
        assert "уже отменена" in cq2.answers[-1]

        # чужой человек не пройдёт
        stranger = FakeMsg(user_id=99)
        assert await m.guard(stranger) is False

    asyncio.run(run())
