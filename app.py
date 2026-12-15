#!/usr/bin/env python3
"""
Banjo - sökbart arkiv för kommentarer och live chat från flera kanaler
(MotVikten, ANJO1, CarlFredrikAlexanderRask).
"""

import os
import re
import sqlite3
from urllib.parse import quote
from flask import Flask, g, jsonify, render_template, request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def resolve_db_path() -> str:
    env_path = os.environ.get("BANJO_DB")
    if env_path:
        return os.path.abspath(env_path)
    for candidate in ("Banjo.db", "banjo.db"):
        full = os.path.join(BASE_DIR, candidate)
        if os.path.exists(full):
            return full
    return os.path.join(BASE_DIR, "Banjo.db")


DB_PATH = resolve_db_path()
VALID_TYPES = {"all", "comment", "live_chat"}
TOKEN_RE = re.compile(r"[0-9A-Za-zÀ-ÖØ-öø-ÿ_]+", re.UNICODE)

app = Flask(__name__)


def open_readonly_connection(path: str) -> sqlite3.Connection:
    if os.path.exists(path):
        uri = f"file:{quote(path)}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
    else:
        conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA cache_size = -16000")
    return conn


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        g.db = open_readonly_connection(DB_PATH)
    return g.db


@app.teardown_appcontext
def close_db(exception=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def build_fts_query(raw_query: str) -> str:
    """
    Bygger ett säkert FTS5-uttryck med implicit AND mellan rena ord
    så specialtecken och FTS5-operatorer inte orsakar syntaxfel.
    """
    tokens = TOKEN_RE.findall(raw_query)
    if not tokens:
        return ""
    return " AND ".join(f'"{t}"' for t in tokens)


def parse_non_negative_int(raw_value: str | None, default: int, max_value: int | None = None) -> int:
    if raw_value is None or raw_value.strip() == "":
        return default
    try:
        val = int(raw_value)
    except (TypeError, ValueError):
        return default
    if val < 0:
        return default
    if max_value is not None:
        return min(val, max_value)
    return val


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/channels")
def api_channels():
    """Returnerar tillgängliga kanaler + antal kommentarer per kanal, för flikarna."""
    try:
        db = get_db()
        rows = db.execute(
            """SELECT v.channel AS channel, COUNT(*) AS n
               FROM comments c
               JOIN videos v ON v.video_id = c.video_id
               WHERE v.channel IS NOT NULL
               GROUP BY v.channel
               ORDER BY n DESC"""
        ).fetchall()
        return jsonify([{"channel": r["channel"], "count": r["n"]} for r in rows])
    except sqlite3.Error as exc:
        app.logger.error("Fel i /api/channels: %s", exc)
        return jsonify({"error": "Databasfel vid hämtning av kanaler"}), 500


@app.route("/api/authors")
def api_authors():
    """Autocomplete: returnerar matchande användarnamn medan man skriver."""
    q = request.args.get("q", "").strip()
    channel = request.args.get("channel", "all").strip()
    if len(q) < 1:
        return jsonify([])

    try:
        db = get_db()
        if channel and channel != "all":
            rows = db.execute(
                """SELECT c.author AS author, COUNT(*) AS n
                   FROM comments c
                   JOIN videos v ON v.video_id = c.video_id
                   WHERE v.channel = ? AND c.author LIKE ? COLLATE NOCASE
                   GROUP BY c.author
                   ORDER BY n DESC
                   LIMIT 10""",
                (channel, f"%{q}%"),
            ).fetchall()
        else:
            rows = db.execute(
                """SELECT author, COUNT(*) AS n
                   FROM comments
                   WHERE author LIKE ? COLLATE NOCASE
                   GROUP BY author
                   ORDER BY n DESC
                   LIMIT 10""",
                (f"%{q}%",),
            ).fetchall()

        return jsonify([{"author": r["author"], "count": r["n"]} for r in rows])
    except sqlite3.Error as exc:
        app.logger.error("Fel i /api/authors: %s", exc)
        return jsonify({"error": "Databasfel vid författarsökning"}), 500


@app.route("/api/search")
def api_search():
    """
    Huvudsökning. Stödjer:
      - author: filtrera på delvis användarnamn
      - q: ett eller flera ord (fritextsökning via FTS5, AND mellan orden)
      - channel: 'all' (default) eller ett specifikt kanalnamn
      - type: 'all' (default), 'comment' eller 'live_chat'
    Minst ett av author/q måste anges.
    """
    author = request.args.get("author", "").strip()
    raw_query = request.args.get("q", "").strip()
    channel = request.args.get("channel", "all").strip()
    comment_type = request.args.get("type", "all").strip()
    if comment_type not in VALID_TYPES:
        comment_type = "all"

    limit = parse_non_negative_int(request.args.get("limit"), default=50, max_value=200)
    offset = parse_non_negative_int(request.args.get("offset"), default=0)

    if not author and not raw_query:
        return jsonify({"results": [], "total": 0})

    fts_query = build_fts_query(raw_query) if raw_query else ""
    if raw_query and not fts_query and not author:
        return jsonify({"results": [], "total": 0})

    try:
        db = get_db()
        params = []
        where = []
        joins = ["JOIN videos v ON v.video_id = c.video_id"]

        if fts_query:
            joins.append("JOIN comments_fts f ON c.id = f.rowid")
            where.append("comments_fts MATCH ?")
            params.append(fts_query)

        if author:
            where.append("c.author LIKE ? COLLATE NOCASE")
            params.append(f"%{author}%")

        if channel and channel != "all":
            where.append("v.channel = ?")
            params.append(channel)

        if comment_type != "all":
            where.append("c.comment_type = ?")
            params.append(comment_type)

        where_sql = " AND ".join(where) if where else "1=1"
        joins_sql = " ".join(joins)

        total = db.execute(
            f"SELECT COUNT(*) FROM comments c {joins_sql} WHERE {where_sql}",
            params,
        ).fetchone()[0]

        rows = db.execute(
            f"""SELECT c.id, c.video_id, c.author, c.message, c.offset_ms,
                       c.like_count, c.comment_type, v.title, v.upload_date, v.channel
                FROM comments c
                {joins_sql}
                WHERE {where_sql}
                ORDER BY v.upload_date DESC, c.offset_ms ASC, c.id DESC
                LIMIT ? OFFSET ?""",
            params + [limit, offset],
        ).fetchall()

        results = []
        for r in rows:
            offset_s = int(r["offset_ms"] / 1000) if r["offset_ms"] else None
            url = f"https://www.youtube.com/watch?v={r['video_id']}"
            if offset_s:
                url += f"&t={offset_s}s"
            results.append({
                "author": r["author"],
                "message": r["message"],
                "video_title": r["title"],
                "upload_date": r["upload_date"],
                "comment_type": r["comment_type"],
                "channel": r["channel"],
                "url": url,
                "offset_s": offset_s,
            })

        return jsonify({"results": results, "total": total})
    except sqlite3.Error as exc:
        app.logger.error("Fel i /api/search: %s", exc)
        return jsonify({"error": "Databasfel vid sökning"}), 500


if __name__ == "__main__":
    if not os.path.exists(DB_PATH):
        print(f"VARNING: hittar ingen databas på {DB_PATH}")
    debug_enabled = os.environ.get("FLASK_DEBUG", "0") == "1"
    app.run(debug=debug_enabled, port=5000)