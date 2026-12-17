"""Минимальный клиент Telegram Bot API на aiohttp (вместо тяжёлого aiogram — экономит ~140 МБ памяти)."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

import aiohttp

log = logging.getLogger(__name__)


class TelegramError(Exception):
    def __init__(self, code: int, description: str):
        super().__init__(f"{code}: {description}")
        self.code = code
        self.description = description


class Telegram:
    def __init__(self, token: str, base: str = "https://api.telegram.org"):
        self._api = f"{base}/bot{token}"
        self._files = f"{base}/file/bot{token}"
        self._session: aiohttp.ClientSession | None = None

    def _s(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=70))
        return self._session

    async def call(self, method: str, **params: Any) -> Any:
        params = {k: v for k, v in params.items() if v is not None}
        for attempt in range(3):
            async with self._s().post(f"{self._api}/{method}", json=params) as resp:
                data = await resp.json(content_type=None)
            if data.get("ok"):
                return data.get("result")
            retry = (data.get("parameters") or {}).get("retry_after")
            if data.get("error_code") == 429 and retry and attempt < 2:
                await asyncio.sleep(min(int(retry), 30))
                continue
            raise TelegramError(data.get("error_code", 0), data.get("description", "unknown error"))
        raise TelegramError(429, "too many requests")

    async def get_updates(self, offset: int | None, timeout: int = 50) -> list[dict]:
        return await self.call(
            "getUpdates", offset=offset, timeout=timeout,
            allowed_updates=["message", "callback_query"],
        )

    async def get_me(self) -> dict:
        return await self.call("getMe")

    async def download(self, file_id: str) -> bytes:
        info = await self.call("getFile", file_id=file_id)
        async with self._s().get(f"{self._files}/{info['file_path']}") as resp:
            resp.raise_for_status()
            return await resp.read()

    async def send(self, chat_id: int, text: str, reply_markup: dict | None = None,
                   reply_to: int | None = None) -> dict:
        return await self.call(
            "sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
            reply_markup=reply_markup, disable_web_page_preview=True,
            reply_parameters={"message_id": reply_to, "allow_sending_without_reply": True} if reply_to else None,
        )

    async def edit(self, chat_id: int, message_id: int, text: str, reply_markup: dict | None = None) -> None:
        try:
            await self.call("editMessageText", chat_id=chat_id, message_id=message_id, text=text,
                            parse_mode="HTML", reply_markup=reply_markup, disable_web_page_preview=True)
        except TelegramError as e:
            if "not modified" not in e.description:
                raise

    async def edit_markup(self, chat_id: int, message_id: int, reply_markup: dict | None) -> None:
        try:
            await self.call("editMessageReplyMarkup", chat_id=chat_id, message_id=message_id,
                            reply_markup=reply_markup)
        except TelegramError as e:
            if "not modified" not in e.description:
                raise

    async def answer(self, callback_id: str, text: str | None = None, alert: bool = False) -> None:
        try:
            await self.call("answerCallbackQuery", callback_query_id=callback_id, text=text, show_alert=alert)
        except TelegramError as e:  # устаревшая кнопка — не страшно
            log.info("answerCallbackQuery: %s", e)

    async def set_commands(self, commands: list[tuple[str, str]]) -> None:
        await self.call("setMyCommands", commands=[{"command": c, "description": d} for c, d in commands])

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()


def inline(rows: list[list[tuple[str, str]]]) -> dict:
    """Инлайн-клавиатура из [(текст, callback_data)]; если data начинается с http — это ссылка."""
    return {"inline_keyboard": [
        [{"text": t, "url": d} if d.startswith("http") else {"text": t, "callback_data": d} for t, d in row]
        for row in rows
    ]}

