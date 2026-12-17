"""Разбор голосовых и текстовых сообщений через Gemini в список операций."""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Literal

from google import genai
from google.genai import errors, types
from pydantic import BaseModel, Field

log = logging.getLogger(__name__)

EXPENSE_CATEGORIES = [
    "Продукты",
    "Кафе и рестораны",
    "Транспорт",
    "Авто",
    "Жильё и ЖКХ",
    "Связь и интернет",
    "Здоровье",
    "Красота и уход",
    "Одежда и обувь",
    "Дом и техника",
    "Дети",
    "Развлечения",
    "Путешествия",
    "Подарки",
    "Подписки",
    "Образование",
    "Прочие расходы",
]
INCOME_CATEGORIES = [
    "Зарплата",
    "Подработка",
    "Подарки",
    "Возврат и кэшбэк",
    "Инвестиции",
    "Прочие доходы",
]
ALL_CATEGORIES = list(dict.fromkeys(EXPENSE_CATEGORIES + INCOME_CATEGORIES))

CATEGORY_HINTS = """\
Расходы:
- Продукты — супермаркеты, рынок, еда и напитки домой, бытовая химия из супермаркета.
- Кафе и рестораны — рестораны, кафе, кофе, фастфуд, доставка готовой еды, бары.
- Транспорт — такси, метро, автобус, электричка, самокаты, аренда байка на день.
- Авто — бензин, ремонт, мойка, парковка, штрафы, страховка машины, аренда байка/машины на месяц.
- Жильё и ЖКХ — аренда жилья, коммуналка, электричество, вода, ремонт квартиры.
- Связь и интернет — мобильная связь, домашний интернет.
- Здоровье — аптека, врачи, анализы, стоматология, медстраховка.
- Красота и уход — парикмахер, маникюр, косметика, массаж, спа.
- Одежда и обувь.
- Дом и техника — мебель, посуда, электроника, бытовая техника, мелочи для дома.
- Дети — всё для детей: игрушки, садик, кружки, детская одежда.
- Развлечения — кино, концерты, хобби, игры, спортзал, бассейн.
- Путешествия — билеты на самолёт/поезд, отели, визы, экскурсии.
- Подарки — подарки другим людям.
- Подписки — онлайн-сервисы, приложения, стриминг, облака.
- Образование — курсы, книги, обучение.
- Прочие расходы — всё, что не подходит выше.
Доходы:
- Зарплата, Подработка (фриланс, разовые заказы), Подарки (подарили деньги),
  Возврат и кэшбэк, Инвестиции (дивиденды, проценты, продажа активов), Прочие доходы."""

WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]


class _Op(BaseModel):
    type: Literal["expense", "income"] = Field(description="expense — расход, income — доход")
    amount: float = Field(description="Сумма, положительное число")
    currency: str = Field(description="Код валюты ISO 4217, например USD, EUR, THB, RUB")
    category: str = Field(description="Ровно одна категория из списка")
    comment: str = Field(description="Коротко: что купили / откуда деньги, где. 1–5 слов")
    date: str = Field(description="Дата операции в формате YYYY-MM-DD")


class _Result(BaseModel):
    transcript: str = Field(description="Дословный текст сообщения (для голосового — расшифровка)")
    operations: list[_Op]
    note: str = Field(description="Пусто, если всё понятно. Иначе короткое пояснение по-русски, что не так")


@dataclass
class Operation:
    type: str  # "expense" | "income"
    amount: float
    currency: str
    category: str
    comment: str
    date: str  # YYYY-MM-DD

    def to_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass
class ParseResult:
    transcript: str
    operations: list[Operation]
    note: str


class ParseError(Exception):
    """Gemini не смог ответить (лимиты, сеть, мусор в ответе)."""


def build_system_prompt(today: date, currency: str) -> str:
    yesterday = today - timedelta(days=1)
    return f"""\
Ты — помощник семейного учёта финансов. Тебе присылают голосовое или текстовое сообщение
на русском (иногда с английскими словами). Найди в нём ВСЕ денежные операции и верни их списком.

Сегодня {today.isoformat()}, {WEEKDAYS[today.weekday()]}. Вчера было {yesterday.isoformat()}.
Валюта по умолчанию: {currency}. Используй её, если валюта не названа явно.

Правила:
1. Одно сообщение может содержать несколько операций: «хлеб 80 и бензин 2000» — это две операции.
   Если перечислено несколько покупок одной суммой («продукты и вода на 500») — одна операция.
2. Расход — потратили, купили, заплатили, оплатили, перевели за что-то. Доход — получили,
   пришла зарплата, вернули долг нам, кэшбэк, продали.
3. Суммы переводи в число: «косарь», «штука» = 1000; «пятихатка» = 500; «сотка» = 100;
   «полтинник» = 50; «полторы тысячи» = 1500; «два с половиной косаря» = 2500; «лям» = 1000000;
   «3к» = 3000. Если сумма не названа — не придумывай, пропусти операцию и напиши об этом в note.
4. Валюта: «доллары/баксы» = USD, «евро» = EUR, «рубли» = RUB, «баты/бат» = THB,
   «донги» = VND, «лиры» = TRY, «тенге» = KZT, «лари» = GEL, «динары» = RSD.
5. Дата: если сказано «вчера», «позавчера», «в пятницу», «3 декабря» — вычисли дату относительно сегодня
   (прошедшая дата, не будущая). Иначе — сегодня.
6. Категория — ровно одна из списка ниже, слово в слово. Для расходов — из «Расходы»,
   для доходов — из «Доходы».
{CATEGORY_HINTS}
7. comment — коротко по-русски: что и где («Лента», «такси до аэропорта», «зарплата Ильи»).
8. transcript — дословно, что сказано в сообщении.
9. Если в сообщении нет денежных операций — operations пустой, в note объясни коротко.
"""


def normalize(raw: _Result, today: date, currency: str) -> ParseResult:
    ops: list[Operation] = []
    notes = [raw.note.strip()] if raw.note and raw.note.strip() else []
    for op in raw.operations:
        amount = round(abs(float(op.amount)), 2)
        if amount <= 0:
            continue
        cats = EXPENSE_CATEGORIES if op.type == "expense" else INCOME_CATEGORIES
        category = op.category.strip()
        if category not in cats:
            category = cats[-1]
        cur = (op.currency or currency).strip().upper()
        if len(cur) != 3 or not cur.isalpha():
            cur = currency
        try:
            d = datetime.strptime(op.date.strip(), "%Y-%m-%d").date()
            if d > today or d < today - timedelta(days=400):
                d = today
        except ValueError:
            d = today
        ops.append(
            Operation(
                type=op.type,
                amount=amount,
                currency=cur,
                category=category,
                comment=op.comment.strip()[:200],
                date=d.isoformat(),
            )
        )
    return ParseResult(transcript=raw.transcript.strip(), operations=ops, note="; ".join(notes))


def pick_models(preferred: tuple[str, ...], available: list[str], limit: int = 4) -> tuple[str, ...]:
    """Из доступных ключу моделей выбирает, какие пробовать по очереди: сначала заданные в настройках,
    потом самые свежие стабильные Flash, потом Flash-Lite."""
    avail = set(available)
    chosen = [m for m in preferred if m in avail]

    def version(name: str, pattern: str) -> float | None:
        m = re.fullmatch(pattern, name)
        return float(m.group(1)) if m else None

    for pattern in (r"gemini-(\d+(?:\.\d+)?)-flash", r"gemini-(\d+(?:\.\d+)?)-flash-lite"):
        found = sorted(((version(n, pattern), n) for n in avail if version(n, pattern) is not None), reverse=True)
        chosen += [n for _, n in found if n not in chosen]
    return tuple(chosen[:limit]) or preferred


class GeminiParser:
    def __init__(self, api_key: str, models: tuple[str, ...], currency: str):
        self._client = genai.Client(api_key=api_key)
        self._models = models
        self._currency = currency
        self._resolved: tuple[str, ...] | None = None

    async def models(self) -> tuple[str, ...]:
        """Список моделей, которые реально есть у ключа (Google периодически переименовывает модели)."""
        if self._resolved is not None:
            return self._resolved
        try:
            names = []
            async for m in await self._client.aio.models.list(config={"page_size": 200}):
                if "generateContent" in (m.supported_actions or []):
                    names.append((m.name or "").removeprefix("models/"))
        except errors.APIError as e:
            log.warning("Не получил список моделей Gemini: %s", e)
            return self._models
        self._resolved = pick_models(self._models, names)
        log.info("Модели Gemini по очереди: %s", ", ".join(self._resolved))
        return self._resolved

    async def parse(self, today: date, *, text: str | None = None,
                    audio: bytes | None = None, mime_type: str = "audio/ogg") -> ParseResult:
        contents: list = []
        if audio is not None:
            contents.append(types.Part.from_bytes(data=audio, mime_type=mime_type))
            contents.append("Разбери это голосовое сообщение.")
        if text:
            contents.append(f"Сообщение: {text}")
        config = types.GenerateContentConfig(
            system_instruction=build_system_prompt(today, self._currency),
            response_mime_type="application/json",
            response_schema=_Result,
            temperature=0.1,
        )
        last_error: Exception | None = None
        for model in await self.models():
            try:
                resp = await self._client.aio.models.generate_content(
                    model=model, contents=contents, config=config
                )
                raw = resp.parsed if isinstance(resp.parsed, _Result) else _Result.model_validate(
                    json.loads(resp.text or "")
                )
                return normalize(raw, today, self._currency)
            except errors.APIError as e:
                log.warning("Gemini %s: %s %s", model, e.code, e)
                last_error = e
                if e.code in (400, 401, 403) and "API key" in str(e):
                    break  # ключ неверный — другие модели не помогут
            except (ValueError, json.JSONDecodeError) as e:
                log.warning("Gemini %s вернул непонятный ответ: %s", model, e)
                last_error = e
        raise ParseError(str(last_error))
