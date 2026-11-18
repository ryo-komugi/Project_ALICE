"""Anonymous messages and short-lived, keyed rate-limit fingerprints."""
import hashlib
import hmac
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

import config

CATEGORIES = ("未分類", "不具合報告", "機能要望", "使い勝手", "質問", "感想・応援", "その他")


@contextmanager
def database():
    path = Path(config.DIR_RUNTIME) / "feedback" / "feedback.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY, body TEXT NOT NULL,
                created_at REAL NOT NULL, category TEXT NOT NULL DEFAULT '未分類',
                category_source TEXT NOT NULL DEFAULT 'unclassified',
                request_key TEXT NOT NULL UNIQUE
            );
            CREATE TABLE IF NOT EXISTS rate_events (fingerprint TEXT NOT NULL, created_at REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS rate_lookup ON rate_events(fingerprint, created_at);
            CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL);
        """)
        db.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in db.execute("PRAGMA table_info(messages)")}
        if "is_public" not in columns:
            db.execute("ALTER TABLE messages ADD COLUMN is_public INTEGER NOT NULL DEFAULT 0")
        db.execute("INSERT OR IGNORE INTO settings VALUES ('rate_secret', ?)", (secrets.token_hex(32),))
        db.commit()
        yield db
        db.commit()
    finally:
        db.close()


def submit(body, request_key, client_ip, is_public=False):
    now = time.time()
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute("SELECT id, body, is_public FROM messages WHERE request_key=?", (request_key,)).fetchone()
        if existing:
            if existing["body"] != body or bool(existing["is_public"]) != is_public:
                raise ValueError("送信内容が変わっています。新しい投稿として送信してください。")
            return existing["id"], False
        secret = db.execute("SELECT value FROM settings WHERE name='rate_secret'").fetchone()[0]
        # Fingerprints are separate from messages and expire after ten minutes.
        fingerprint = hmac.new(secret.encode(), client_ip.encode(), hashlib.sha256).hexdigest()
        db.execute("DELETE FROM rate_events WHERE created_at <= ?", (now - 600,))
        events = db.execute("SELECT created_at FROM rate_events WHERE fingerprint=?", (fingerprint,)).fetchall()
        if len(events) >= 3 or any(now - row[0] < 15 for row in events):
            raise OverflowError("続けて送信できません。しばらく待ってからお試しください。")
        result = db.execute("INSERT INTO messages(body, created_at, request_key, is_public) VALUES (?, ?, ?, ?)", (body, now, request_key, int(is_public)))
        db.execute("INSERT INTO rate_events VALUES (?, ?)", (fingerprint, now))
        return result.lastrowid, True


def list_messages(query="", category="", page=1):
    # instr treats %, _ and backslashes as literal search characters.
    where = "WHERE instr(lower(body), lower(?)) > 0 AND (? = '' OR category = ?)"
    args = (query, category, category)
    with database() as db:
        total = db.execute("SELECT count(*) FROM messages " + where, args).fetchone()[0]
        rows = db.execute("SELECT id, body, created_at, category, category_source FROM messages " + where +
                          " ORDER BY id DESC LIMIT 50 OFFSET ?", (*args, (page - 1) * 50)).fetchall()
    return {"messages": [dict(row) for row in rows], "total": total, "page": page, "categories": CATEGORIES}


def public_messages(query="", page=1):
    with database() as db:
        where = "WHERE is_public=1 AND instr(lower(body), lower(?)) > 0"
        total = db.execute("SELECT count(*) FROM messages " + where, (query,)).fetchone()[0]
        rows = db.execute("SELECT body, created_at FROM messages " + where +
                          " ORDER BY id DESC LIMIT 50 OFFSET ?", (query, (page - 1) * 50)).fetchall()
    return {"messages": [dict(row) for row in rows], "total": total, "page": page}


def update_category(message_id, category, source="manual"):
    with database() as db:
        # A delayed AI response must never overwrite a manual correction.
        where = " AND category_source = 'unclassified'" if source == "ai" else ""
        return db.execute("UPDATE messages SET category=?, category_source=? WHERE id=?" + where,
                          (category, source, message_id)).rowcount
