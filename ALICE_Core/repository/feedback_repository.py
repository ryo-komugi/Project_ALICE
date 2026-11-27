"""Anonymous messages with idempotent submissions."""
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
        """)
        db.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in db.execute("PRAGMA table_info(messages)")}
        if "is_public" not in columns:
            db.execute("ALTER TABLE messages ADD COLUMN is_public INTEGER NOT NULL DEFAULT 0")
        if "deleted" not in columns:
            db.execute("ALTER TABLE messages ADD COLUMN deleted INTEGER NOT NULL DEFAULT 0")
        db.commit()
        yield db
        db.commit()
    finally:
        db.close()


def submit(body, request_key, is_public=False):
    now = time.time()
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute("SELECT id, body, is_public FROM messages WHERE request_key=?", (request_key,)).fetchone()
        if existing:
            if existing["body"] != body or bool(existing["is_public"]) != is_public:
                raise ValueError("送信内容が変わっています。新しい投稿として送信してください。")
            return existing["id"], False
        result = db.execute("INSERT INTO messages(body, created_at, request_key, is_public) VALUES (?, ?, ?, ?)", (body, now, request_key, int(is_public)))
        return result.lastrowid, True


def list_messages(query="", category="", page=1):
    # instr treats %, _ and backslashes as literal search characters.
    where = "WHERE deleted=0 AND instr(lower(body), lower(?)) > 0 AND (? = '' OR category = ?)"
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


def deletion_candidates():
    with database() as db:
        return [dict(row) for row in db.execute(
            "SELECT id, body, created_at FROM messages WHERE is_public=1 ORDER BY id DESC"
        )]


def delete_public_messages(ids):
    # Keep the used ID and retry key so a delayed request cannot recreate a post
    # or apply an old selection to a newer post. Erase the message itself.
    with database() as db:
        return db.executemany(
            "UPDATE messages SET body='', category='未分類', category_source='deleted', "
            "is_public=0, deleted=1 WHERE id=? AND is_public=1",
            ((message_id,) for message_id in ids),
        ).rowcount


def update_category(message_id, category, source="manual"):
    with database() as db:
        # A delayed AI response must never overwrite a manual correction.
        where = " AND category_source = 'unclassified'" if source == "ai" else ""
        return db.execute("UPDATE messages SET category=?, category_source=? WHERE deleted=0 AND id=?" + where,
                          (category, source, message_id)).rowcount
