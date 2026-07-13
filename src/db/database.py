"""
src/db/database.py

Schema mirrors the reference bot's database.py exactly, plus:
  - preferred_language column (default 'vi') added via ALTER TABLE migration
  - lang_prefs table for users who haven't registered yet (language selection on /start)
"""

import logging
import sqlite3
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger(__name__)

_DB_PATH: str = "data/ufl.db"


def set_db_path(path: str) -> None:
    global _DB_PATH
    _DB_PATH = path


def _conn() -> sqlite3.Connection:
    Path(_DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(_DB_PATH, check_same_thread=False, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    return con


def initialize_database() -> None:
    with _conn() as con:
        con.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_chat_id    TEXT UNIQUE NOT NULL,
                student_id          TEXT NOT NULL,
                encrypted_password  TEXT NOT NULL,
                session_cookies     TEXT,
                last_schedule_hash  TEXT,
                last_grade_hash     TEXT,
                created_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_info           TEXT,
                last_schedule       TEXT,
                last_grades         TEXT,
                preferred_language  TEXT NOT NULL DEFAULT 'vi',
                last_training       TEXT,
                last_training_hash  TEXT
            );

            CREATE TABLE IF NOT EXISTS onboarding_tokens (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_chat_id TEXT NOT NULL,
                token            TEXT UNIQUE NOT NULL,
                created_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS webapp_sessions (
                token            TEXT PRIMARY KEY,
                telegram_chat_id TEXT NOT NULL,
                created_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            -- Stores language preference for users who haven't registered yet
            CREATE TABLE IF NOT EXISTS lang_prefs (
                telegram_chat_id TEXT PRIMARY KEY,
                lang             TEXT NOT NULL DEFAULT 'vi',
                updated_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        # Safe migrations: add columns if they don't exist on older DBs
        for col_def in [
            "ALTER TABLE users ADD COLUMN preferred_language TEXT NOT NULL DEFAULT 'vi'",
            "ALTER TABLE users ADD COLUMN last_training TEXT",
            "ALTER TABLE users ADD COLUMN last_training_hash TEXT",
            "ALTER TABLE users ADD COLUMN last_exam TEXT",
            "ALTER TABLE users ADD COLUMN last_exam_hash TEXT",
        ]:
            try:
                con.execute(col_def)
            except sqlite3.OperationalError:
                pass  # Column already exists
    log.info("Database ready at %s", _DB_PATH)


# ── Language preference helpers ────────────────────────────────────────────────

def get_user_lang(chat_id: str) -> str:
    """
    Returns the user's preferred language. Checks users table first,
    then lang_prefs (for pre-registration language selection).
    Falls back to 'vi'.
    """
    with _conn() as con:
        # Registered user
        row = con.execute(
            "SELECT preferred_language FROM users WHERE telegram_chat_id = ?", (chat_id,)
        ).fetchone()
        if row:
            return row["preferred_language"] or "vi"
        # Pre-registration pref
        row2 = con.execute(
            "SELECT lang FROM lang_prefs WHERE telegram_chat_id = ?", (chat_id,)
        ).fetchone()
        return row2["lang"] if row2 else "vi"


def set_user_lang(chat_id: str, lang: str) -> None:
    """
    Saves language preference.
    Updates users table if registered, otherwise lang_prefs.
    """
    with _conn() as con:
        existing = con.execute(
            "SELECT id FROM users WHERE telegram_chat_id = ?", (chat_id,)
        ).fetchone()
        if existing:
            con.execute(
                "UPDATE users SET preferred_language = ? WHERE telegram_chat_id = ?",
                (lang, chat_id)
            )
        # Always update lang_prefs too so preference survives registration
        con.execute("""
            INSERT INTO lang_prefs (telegram_chat_id, lang, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(telegram_chat_id) DO UPDATE SET
                lang = excluded.lang,
                updated_at = CURRENT_TIMESTAMP
        """, (chat_id, lang))


# ── Onboarding tokens ──────────────────────────────────────────────────────────

def get_onboarding_token(chat_id: str) -> Optional[str]:
    with _conn() as con:
        row = con.execute(
            "SELECT token FROM onboarding_tokens WHERE telegram_chat_id = ?", (chat_id,)
        ).fetchone()
    return row["token"] if row else None


def save_onboarding_token(chat_id: str, token: str) -> None:
    with _conn() as con:
        existing = con.execute(
            "SELECT id FROM onboarding_tokens WHERE telegram_chat_id = ?", (chat_id,)
        ).fetchone()
        if existing:
            con.execute(
                "UPDATE onboarding_tokens SET token = ?, created_at = CURRENT_TIMESTAMP WHERE telegram_chat_id = ?",
                (token, chat_id)
            )
        else:
            con.execute(
                "INSERT INTO onboarding_tokens (telegram_chat_id, token) VALUES (?, ?)",
                (chat_id, token)
            )


# ── Users ──────────────────────────────────────────────────────────────────────

def get_user_by_chat_id(chat_id: str) -> Optional[dict]:
    with _conn() as con:
        row = con.execute(
            "SELECT * FROM users WHERE telegram_chat_id = ?", (chat_id,)
        ).fetchone()
    return dict(row) if row else None


def upsert_user(chat_id: str, student_id: str, encrypted_password: str) -> None:
    with _conn() as con:
        # Carry over any pre-registration language preference
        pref = con.execute(
            "SELECT lang FROM lang_prefs WHERE telegram_chat_id = ?", (chat_id,)
        ).fetchone()
        lang = pref["lang"] if pref else "vi"

        existing = con.execute(
            "SELECT id FROM users WHERE telegram_chat_id = ?", (chat_id,)
        ).fetchone()
        if existing:
            con.execute(
                "UPDATE users SET student_id = ?, encrypted_password = ? WHERE telegram_chat_id = ?",
                (student_id, encrypted_password, chat_id)
            )
        else:
            con.execute(
                "INSERT INTO users (telegram_chat_id, student_id, encrypted_password, preferred_language)"
                " VALUES (?, ?, ?, ?)",
                (chat_id, student_id, encrypted_password, lang)
            )


def delete_user_by_chat_id(chat_id: str) -> None:
    with _conn() as con:
        con.execute("DELETE FROM onboarding_tokens WHERE telegram_chat_id = ?", (chat_id,))
        con.execute("DELETE FROM users WHERE telegram_chat_id = ?", (chat_id,))
        # Keep lang_prefs so language is remembered even after logout


def get_active_users() -> list[dict]:
    with _conn() as con:
        rows = con.execute(
            "SELECT * FROM users WHERE encrypted_password IS NOT NULL"
        ).fetchall()
    return [dict(r) for r in rows]


def save_session_cookies(user_id: int, raw_cookies: str) -> None:
    with _conn() as con:
        con.execute(
            "UPDATE users SET session_cookies = ? WHERE id = ?",
            (raw_cookies, user_id)
        )


def update_user_hashes(user_id: int, **kwargs: Any) -> None:
    col_map = {
        "schedule_hash":   "last_schedule_hash",
        "schedule_text":   "last_schedule",
        "grade_hash":      "last_grade_hash",
        "grade_text":      "last_grades",
        "info":            "last_info",
        "session_cookies": "session_cookies",
        "training_hash":   "last_training_hash",
        "training_text":   "last_training",
        "exam_hash":       "last_exam_hash",
        "exam_text":       "last_exam",
    }
    sets, vals = [], []
    for key, col in col_map.items():
        if key in kwargs and kwargs[key] is not None:
            sets.append(f"{col} = ?")
            vals.append(kwargs[key])
    if not sets:
        return
    vals.append(user_id)
    with _conn() as con:
        con.execute(f"UPDATE users SET {', '.join(sets)} WHERE id = ?", vals)


# ── Mini App sessions ──────────────────────────────────────────────────────────

def save_webapp_session(token: str, chat_id: str) -> None:
    with _conn() as con:
        con.execute(
            "INSERT INTO webapp_sessions (token, telegram_chat_id) VALUES (?, ?)"
            " ON CONFLICT(token) DO UPDATE SET telegram_chat_id = excluded.telegram_chat_id,"
            " created_at = CURRENT_TIMESTAMP",
            (token, chat_id)
        )
        con.execute("DELETE FROM webapp_sessions WHERE created_at < datetime('now', '-1 day')")


def get_webapp_session(token: str) -> Optional[str]:
    with _conn() as con:
        row = con.execute(
            "SELECT telegram_chat_id FROM webapp_sessions"
            " WHERE token = ? AND created_at > datetime('now', '-1 day')",
            (token,)
        ).fetchone()
    return row["telegram_chat_id"] if row else None
