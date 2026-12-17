"""Локальная база бота (SQLite): кто имеет доступ, приглашения и последние записи для отмены/правки."""
from __future__ import annotations

import json
import secrets
import sqlite3
import time
from dataclasses import dataclass


@dataclass
class Batch:
    batch_id: str
    user_id: int
    ops: list[dict]  # каждая операция с полем "id" — ID строки в таблице
    undone: bool


class Storage:
    def __init__(self, path: str):
        self._db = sqlite3.connect(path)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY, name TEXT NOT NULL, role TEXT NOT NULL, added_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS invites (
                code TEXT PRIMARY KEY, created_by INTEGER NOT NULL, used_by INTEGER, created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS batches (
                batch_id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, ops TEXT NOT NULL,
                undone INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL);
            """
        )
        self._db.commit()

    # --- доступ ---
    def has_owner(self) -> bool:
        return self._db.execute("SELECT 1 FROM users WHERE role='owner'").fetchone() is not None

    def is_allowed(self, user_id: int) -> bool:
        return self._db.execute("SELECT 1 FROM users WHERE id=?", (user_id,)).fetchone() is not None

    def is_owner(self, user_id: int) -> bool:
        return self._db.execute(
            "SELECT 1 FROM users WHERE id=? AND role='owner'", (user_id,)
        ).fetchone() is not None

    def add_user(self, user_id: int, name: str, role: str) -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO users (id, name, role, added_at) VALUES (?, ?, ?, ?)",
            (user_id, name, role, int(time.time())),
        )
        self._db.commit()

    def claim_owner(self, user_id: int, name: str) -> bool:
        """Первый, кто написал боту после установки, становится владельцем."""
        with self._db:
            if self.has_owner():
                return False
            self._db.execute(
                "INSERT OR REPLACE INTO users (id, name, role, added_at) VALUES (?, ?, 'owner', ?)",
                (user_id, name, int(time.time())),
            )
        return True

    def user_name(self, user_id: int) -> str | None:
        row = self._db.execute("SELECT name FROM users WHERE id=?", (user_id,)).fetchone()
        return row[0] if row else None

    def set_name(self, user_id: int, name: str) -> None:
        self._db.execute("UPDATE users SET name=? WHERE id=?", (name, user_id))
        self._db.commit()

    def users(self) -> list[tuple[int, str, str]]:
        return self._db.execute("SELECT id, name, role FROM users ORDER BY added_at").fetchall()

    def remove_user(self, user_id: int) -> bool:
        cur = self._db.execute("DELETE FROM users WHERE id=? AND role!='owner'", (user_id,))
        self._db.commit()
        return cur.rowcount > 0

    # --- приглашения ---
    def create_invite(self, created_by: int) -> str:
        code = secrets.token_urlsafe(12)
        self._db.execute(
            "INSERT INTO invites (code, created_by, created_at) VALUES (?, ?, ?)",
            (code, created_by, int(time.time())),
        )
        self._db.commit()
        return code

    def use_invite(self, code: str, user_id: int) -> bool:
        with self._db:
            row = self._db.execute(
                "SELECT used_by, created_at FROM invites WHERE code=?", (code,)
            ).fetchone()
            if not row or row[0] is not None or time.time() - row[1] > 7 * 86400:
                return False
            self._db.execute("UPDATE invites SET used_by=? WHERE code=?", (user_id, code))
        return True

    # --- записи ---
    def save_batch(self, user_id: int, ops: list[dict]) -> str:
        batch_id = secrets.token_hex(4)
        self._db.execute(
            "INSERT INTO batches (batch_id, user_id, ops, created_at) VALUES (?, ?, ?, ?)",
            (batch_id, user_id, json.dumps(ops, ensure_ascii=False), int(time.time())),
        )
        self._db.commit()
        return batch_id

    def get_batch(self, batch_id: str) -> Batch | None:
        row = self._db.execute(
            "SELECT batch_id, user_id, ops, undone FROM batches WHERE batch_id=?", (batch_id,)
        ).fetchone()
        return Batch(row[0], row[1], json.loads(row[2]), bool(row[3])) if row else None

    def last_batch(self, user_id: int) -> Batch | None:
        row = self._db.execute(
            "SELECT batch_id FROM batches WHERE user_id=? AND undone=0 ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (user_id,),
        ).fetchone()
        return self.get_batch(row[0]) if row else None

    def update_batch_ops(self, batch_id: str, ops: list[dict]) -> None:
        self._db.execute(
            "UPDATE batches SET ops=? WHERE batch_id=?", (json.dumps(ops, ensure_ascii=False), batch_id)
        )
        self._db.commit()

    def mark_undone(self, batch_id: str) -> None:
        self._db.execute("UPDATE batches SET undone=1 WHERE batch_id=?", (batch_id,))
        self._db.commit()

    # --- разное ---
    def get(self, key: str) -> str | None:
        row = self._db.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
        return row[0] if row else None

    def set(self, key: str, value: str) -> None:
        self._db.execute("INSERT OR REPLACE INTO kv (k, v) VALUES (?, ?)", (key, value))
        self._db.commit()
