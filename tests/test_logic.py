from datetime import date

import pytest

from bot.parser import (INCOME_CATEGORIES, GeminiParser, build_system_prompt, normalize, parse_json,
                        response_text)
from bot.storage import Storage
from bot.texts import batch_text, money, month_bounds, shift_month, stats_text

TODAY = date(2026, 12, 17)


def op(**kw):
    base = dict(type="expense", amount=100, currency="usd", category="Продукты", comment="Лента",
                date="2026-12-17")
    base.update(kw)
    return base


def test_normalize_fixes_bad_fields():
    raw = dict(transcript=" хлеб ", note="", operations=[
        op(),
        op(amount=-50, category="Еда", date="2027-01-01"),           # чужая категория, будущая дата
        op(type="income", category="Продукты", currency="баты"),     # доход с категорией расхода
        op(amount=0),                                                 # пустая сумма — выкидываем
        op(date="вчера"),                                             # мусор в дате
        op(amount="сто"),                                             # не число — выкидываем
        "мусор",
    ])
    res = normalize(raw, TODAY, "THB")
    assert res.transcript == "хлеб"
    assert [o.amount for o in res.operations] == [100, 50, 100, 100]
    assert res.operations[0].currency == "USD"
    assert res.operations[1].category == "Прочие расходы"
    assert res.operations[1].date == "2026-12-17"
    assert res.operations[2].category == INCOME_CATEGORIES[-1]
    assert res.operations[2].currency == "THB"
    assert res.operations[3].date == "2026-12-17"


def test_prompt_has_dates_and_currency():
    p = build_system_prompt(TODAY, "THB")
    assert "2026-12-17, четверг" in p and "2026-12-16" in p and "THB" in p


def test_money_and_months():
    assert money(3400, "THB") == "3 400 THB"
    assert money(5.5, "USD") == "5,50 USD"
    assert month_bounds("2026-12") == ("2026-12-01", "2027-01-01")
    assert shift_month("2026-01", -1) == "2025-12"
    assert shift_month("2026-12", 1) == "2027-01"


def test_batch_text():
    ops = [
        dict(type="expense", amount=3400, currency="THB", category="Продукты", comment="Лента", date="2026-12-17"),
        dict(type="income", amount=2000, currency="USD", category="Зарплата", comment="", date="2026-12-16"),
    ]
    t = batch_text(ops, "продукты <3400>", TODAY)
    assert "Записал 2 операции" in t
    assert "1. 🔻 3 400 THB · Продукты · Лента" in t
    assert "2. 🟢 2 000 USD · Зарплата · 16.12" in t
    assert "&lt;3400&gt;" in t
    assert "<s>" in batch_text(ops, "", TODAY, undone=True)


def test_stats():
    rows = [
        dict(type="expense", amount=100, currency="THB", category="Продукты", who="Илья"),
        dict(type="expense", amount=300, currency="THB", category="Кафе и рестораны", who="Аня"),
        dict(type="income", amount=1000, currency="THB", category="Зарплата", who="Илья"),
        dict(type="expense", amount="мусор", currency="THB", category="Продукты", who="Илья"),
    ]
    t = stats_text(rows, "2026-12")
    assert "Декабрь 2026" in t
    assert "Расходы: <b>400 THB</b>" in t
    assert "Баланс: <b>+600 THB</b>" in t
    assert "Кафе и рестораны — 300 THB (75%)" in t
    assert "Аня — 300 THB" in t
    assert "Записей пока нет" in stats_text([], "2026-11")


def test_storage_owner_invites_batches(tmp_path):
    s = Storage(str(tmp_path / "t.db"))
    assert s.claim_owner(1, "Илья") is True
    assert s.claim_owner(2, "Чужой") is False
    assert s.is_owner(1) and not s.is_allowed(2)
    code = s.create_invite(1)
    assert s.use_invite(code, 2) is True
    assert s.use_invite(code, 3) is False  # одноразовая
    assert s.use_invite("нет-такого", 3) is False
    s.add_user(2, "Аня", "member")
    assert s.is_allowed(2) and not s.is_owner(2)
    assert s.remove_user(1) is False  # владельца не удалить

    b1 = s.save_batch(1, [{"id": "x1", "category": "Продукты"}])
    b2 = s.save_batch(1, [{"id": "x2", "category": "Кафе"}])
    assert s.last_batch(1).batch_id == b2
    s.mark_undone(b2)
    assert s.last_batch(1).batch_id == b1
    s.update_batch_ops(b1, [{"id": "x1", "category": "Дети"}])
    assert s.get_batch(b1).ops[0]["category"] == "Дети"
    assert s.last_batch(2) is None


def test_pick_models():
    from bot.parser import pick_models
    avail = ["gemini-2.5-flash", "gemini-3.5-flash", "gemini-3.8-flash", "gemini-3.1-flash-lite",
             "gemini-3.8-flash-tts", "gemini-3-pro-preview", "gemini-flash-latest", "gemini-embedding-2"]
    assert pick_models(("gemini-flash-latest", "нет-такой"), avail) == (
        "gemini-flash-latest", "gemini-3.8-flash", "gemini-3.5-flash", "gemini-2.5-flash")
    assert pick_models(("x",), ["gemini-3.1-flash-lite"]) == ("gemini-3.1-flash-lite",)
    assert pick_models(("x",), []) == ("x",)


def test_normalize_string_amount_and_garbage():
    res = normalize({"operations": [op(amount="1 500,50")]}, TODAY, "USD")
    assert res.operations[0].amount == 1500.5 and res.transcript == "" and res.note == ""
    with pytest.raises(ValueError):
        normalize(["не объект"], TODAY, "USD")


def test_response_text_and_json():
    data = {"candidates": [{"content": {"parts": [{"text": "думаю…", "thought": True},
                                                  {"text": '```json\n{"a": 1}\n```'}]}}]}
    assert parse_json(response_text(data)) == {"a": 1}
    with pytest.raises(ValueError):
        response_text({"promptFeedback": {"blockReason": "SAFETY"}})
    with pytest.raises(ValueError):
        response_text({"candidates": [{"content": {"parts": []}, "finishReason": "MAX_TOKENS"}]})


def test_build_body():
    p = GeminiParser("k", ("m",), "THB")
    b = p.build_body(TODAY, None, b"\x00\x01", "audio/ogg")
    parts = b["contents"][0]["parts"]
    assert parts[0]["inlineData"] == {"mimeType": "audio/ogg", "data": "AAE="}
    assert b["generationConfig"]["responseSchema"]["type"] == "OBJECT"
    b2 = p.build_body(TODAY, "кофе 5", None, "audio/ogg", with_schema=False)
    assert "responseSchema" not in b2["generationConfig"]
    assert "ТОЛЬКО JSON" in b2["systemInstruction"]["parts"][0]["text"]
    assert b2["contents"][0]["parts"] == [{"text": "Сообщение: кофе 5"}]


def test_miniapp_categories_in_sync():
    """Категории в мини-приложении должны совпадать с категориями бота."""
    import json
    import pathlib
    import re
    from bot.parser import EXPENSE_CATEGORIES
    html = (pathlib.Path(__file__).parent.parent / "docs" / "index.html").read_text(encoding="utf-8")
    exp = json.loads(re.search(r"const EXPENSE = (\[.*?\]);", html, re.S).group(1))
    inc = json.loads(re.search(r"const INCOME = (\[.*?\]);", html, re.S).group(1))
    assert exp == EXPENSE_CATEGORIES and inc == INCOME_CATEGORIES
