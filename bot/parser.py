"""Разбор голосовых и текстовых сообщений через Gemini в список операций."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import aiohttp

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


OP_FIELDS = ["type", "amount", "currency", "category", "comment", "date"]

# Схема ответа для Gemini (формат OpenAPI, как в API generateContent).
RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "transcript": {"type": "STRING", "description": "Дословный текст сообщения (для голосового — расшифровка)"},
        "operations": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "type": {"type": "STRING", "enum": ["expense", "income"],
                             "description": "expense — расход, income — доход"},
                    "amount": {"type": "NUMBER", "description": "Сумма, положительное число"},
                    "currency": {"type": "STRING", "description": "Код валюты ISO 4217: USD, EUR, THB, RUB…"},
                    "category": {"type": "STRING", "enum": ALL_CATEGORIES},
                    "comment": {"type": "STRING", "description": "Коротко: что и где, 1–5 слов"},
                    "date": {"type": "STRING", "description": "Дата операции YYYY-MM-DD"},
                },
                "required": OP_FIELDS,
                "propertyOrdering": OP_FIELDS,
            },
        },
        "note": {"type": "STRING", "description": "Пусто, если всё понятно; иначе короткое пояснение"},
    },
    "required": ["transcript", "operations", "note"],
    "propertyOrdering": ["transcript", "operations", "note"],
}

JSON_FORMAT_HINT = """
Ответь ТОЛЬКО JSON без пояснений, строго такого вида:
{"transcript": "...", "operations": [{"type": "expense|income", "amount": 123.45, "currency": "USD",
"category": "...", "comment": "...", "date": "YYYY-MM-DD"}], "note": ""}"""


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


def _str(v) -> str:
    return v.strip() if isinstance(v, str) else ""


def normalize(raw: dict, today: date, currency: str) -> ParseResult:
    """Проверяет и чинит ответ модели: чужие категории, будущие даты, странные валюты, мусор."""
    if not isinstance(raw, dict):
        raise ValueError("ответ не JSON-объект")
    ops: list[Operation] = []
    for op in raw.get("operations") or []:
        if not isinstance(op, dict):
            continue
        try:
            amount = round(abs(float(str(op.get("amount", "")).replace(",", ".").replace(" ", ""))), 2)
        except ValueError:
            continue
        if amount <= 0:
            continue
        kind = "income" if _str(op.get("type")).lower() == "income" else "expense"
        cats = EXPENSE_CATEGORIES if kind == "expense" else INCOME_CATEGORIES
        category = _str(op.get("category"))
        if category not in cats:
            category = cats[-1]
        cur = (_str(op.get("currency")) or currency).upper()
        if len(cur) != 3 or not cur.isalpha() or not cur.isascii():
            cur = currency
        try:
            d = datetime.strptime(_str(op.get("date")), "%Y-%m-%d").date()
            if d > today or d < today - timedelta(days=400):
                d = today
        except ValueError:
            d = today
        ops.append(Operation(kind, amount, cur, category, _str(op.get("comment"))[:200], d.isoformat()))
    return ParseResult(transcript=_str(raw.get("transcript")), operations=ops, note=_str(raw.get("note")))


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


class GeminiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"{status}: {message}")
        self.status = status
        self.message = message


def response_text(data: dict) -> str:
    """Достаёт текст ответа из generateContent (без «мыслей» модели)."""
    cands = data.get("candidates") or []
    if not cands:
        reason = (data.get("promptFeedback") or {}).get("blockReason", "пустой ответ")
        raise ValueError(f"Gemini не ответил: {reason}")
    parts = (cands[0].get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
    if not text.strip():
        raise ValueError(f"пустой ответ, finishReason={cands[0].get('finishReason')}")
    return text


def parse_json(text: str) -> dict:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    return json.loads(text)


class GeminiParser:
    def __init__(self, api_key: str, models: tuple[str, ...], currency: str,
                 base: str = "https://generativelanguage.googleapis.com/v1beta"):
        self._key = api_key
        self._base = base
        self._models = models
        self._currency = currency
        self._resolved: tuple[str, ...] | None = None
        self._session: aiohttp.ClientSession | None = None

    def _s(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=45), headers={"x-goog-api-key": self._key}
            )
        return self._session

    async def _request(self, method: str, path: str, body: dict | None = None) -> dict:
        async with self._s().request(method, f"{self._base}/{path}", json=body) as resp:
            data = await resp.json(content_type=None)
            if resp.status != 200:
                err = (data or {}).get("error") or {}
                raise GeminiError(resp.status, err.get("message") or str(data)[:200])
            return data

    async def models(self) -> tuple[str, ...]:
        """Модели, которые реально есть у ключа (Google периодически переименовывает модели)."""
        if self._resolved is not None:
            return self._resolved
        names: list[str] = []
        token = None
        try:
            for _ in range(10):
                q = "models?pageSize=1000" + (f"&pageToken={token}" if token else "")
                data = await self._request("GET", q)
                for m in data.get("models") or []:
                    if "generateContent" in (m.get("supportedGenerationMethods") or []):
                        names.append((m.get("name") or "").removeprefix("models/"))
                token = data.get("nextPageToken")
                if not token:
                    break
        except (GeminiError, aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            log.warning("Не получил список моделей Gemini: %s", e)
            return self._models
        self._resolved = pick_models(self._models, names)
        log.info("Модели Gemini по очереди: %s", ", ".join(self._resolved))
        return self._resolved

    def build_body(self, today: date, text: str | None, audio: bytes | None, mime_type: str,
                   with_schema: bool = True) -> dict:
        parts: list[dict] = []
        if audio is not None:
            parts.append({"inlineData": {"mimeType": mime_type, "data": base64.b64encode(audio).decode()}})
            parts.append({"text": "Разбери это голосовое сообщение."})
        if text:
            parts.append({"text": f"Сообщение: {text}"})
        prompt = build_system_prompt(today, self._currency)
        config: dict = {"responseMimeType": "application/json", "temperature": 0.1}
        if with_schema:
            config["responseSchema"] = RESPONSE_SCHEMA
        else:
            prompt += JSON_FORMAT_HINT
        return {
            "systemInstruction": {"parts": [{"text": prompt}]},
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": config,
        }

    async def parse(self, today: date, *, text: str | None = None,
                    audio: bytes | None = None, mime_type: str = "audio/ogg") -> ParseResult:
        last_error: Exception | None = None
        for model in await self.models():
            for with_schema in (True, False):
                body = self.build_body(today, text, audio, mime_type, with_schema)
                try:
                    data = await self._request("POST", f"models/{model}:generateContent", body)
                    return normalize(parse_json(response_text(data)), today, self._currency)
                except GeminiError as e:
                    log.warning("Gemini %s: %r", model, e)
                    last_error = e
                    if e.status in (400, 401, 403) and "API key" in e.message:
                        raise ParseError("ключ Gemini не принят") from e
                    if e.status == 400 and with_schema:
                        continue  # модель не приняла схему — пробуем без неё
                    break  # 404/429/5xx — следующая модель
                except (ValueError, aiohttp.ClientError, asyncio.TimeoutError) as e:
                    log.warning("Gemini %s: %r", model, e)
                    last_error = e
                    break
        raise ParseError(str(last_error))

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()
