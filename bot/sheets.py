"""Клиент Google-таблицы: общается со скриптом Apps Script, опубликованным как веб-приложение."""
from __future__ import annotations

import asyncio
import json
import logging

import aiohttp

log = logging.getLogger(__name__)


class SheetError(Exception):
    pass


class Sheet:
    def __init__(self, url: str, secret: str):
        self._url = url
        self._secret = secret
        self._session: aiohttp.ClientSession | None = None

    async def _call(self, action: str, **payload) -> dict:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60))
        body = {"secret": self._secret, "action": action, **payload}
        try:
            # Apps Script отвечает редиректом 302 на страницу с результатом — aiohttp идёт за ним сам.
            async with self._session.post(self._url, json=body, allow_redirects=True) as resp:
                text = await resp.text()
                if resp.status != 200:
                    raise SheetError(f"HTTP {resp.status}: {text[:200]}")
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise SheetError(f"сеть: {e or type(e).__name__}") from e
        try:
            data = json.loads(text)
        except ValueError as e:
            raise SheetError(f"таблица ответила не JSON: {text[:200]}") from e
        if not data.get("ok"):
            raise SheetError(data.get("error") or "неизвестная ошибка таблицы")
        return data

    async def info(self) -> dict:
        return await self._call("info")

    async def append(self, rows: list[dict]) -> None:
        await self._call("append", rows=rows)

    async def delete(self, ids: list[str]) -> int:
        data = await self._call("delete", ids=ids)
        return int(data.get("deleted", 0))

    async def update(self, row_id: str, fields: dict) -> None:
        await self._call("update", id=row_id, fields=fields)

    async def list(self, date_from: str, date_to: str) -> list[dict]:
        data = await self._call("list", **{"from": date_from, "to": date_to})
        return data.get("rows", [])

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()
