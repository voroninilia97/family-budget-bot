"""Настройки бота: читаются из переменных окружения (на сервере — /etc/budget-bot.env)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from zoneinfo import ZoneInfo


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Не задана переменная окружения {name}")
    return value


@dataclass(frozen=True)
class Config:
    bot_token: str
    gemini_api_key: str
    sheet_url: str
    sheet_secret: str
    gemini_models: tuple[str, ...]
    currency: str
    tz: ZoneInfo
    db_path: str
    webapp_url: str

    @classmethod
    def from_env(cls) -> "Config":
        models = os.environ.get(
            "GEMINI_MODELS", "gemini-flash-latest,gemini-3.5-flash,gemini-flash-lite-latest"
        )
        return cls(
            bot_token=_required("BOT_TOKEN"),
            gemini_api_key=_required("GEMINI_API_KEY"),
            sheet_url=_required("SHEET_URL"),
            sheet_secret=_required("SHEET_SECRET"),
            gemini_models=tuple(m.strip() for m in models.split(",") if m.strip()),
            currency=os.environ.get("CURRENCY", "USD").strip().upper() or "USD",
            tz=ZoneInfo(os.environ.get("TIMEZONE", "UTC").strip() or "UTC"),
            db_path=os.environ.get("DB_PATH", "bot.db"),
            webapp_url=os.environ.get("WEBAPP_URL", "https://voroninilia97.github.io/family-budget-bot/").strip(),
        )
