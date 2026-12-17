#!/usr/bin/env python3
"""MongoGuard Flask app backed by Neon PostgreSQL."""
import os
import psycopg
from psycopg.rows import dict_row
from flask import Flask, jsonify, render_template, request

DATABASE_URL = os.environ.get("DATABASE_URL") or os.environ.get("NEON_DATABASE_URL")
VALID_TYPES = {"all", "comment", "live_chat"}
app = Flask(__name__)

def rows(sql, params=()):
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL saknas; konfigurera Neon-anslutningen i driftmiljön.")
    with psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=10) as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()

def as_int(value, default, maximum=None):
    try:
        n = int(value)
        if n < 0: return default
        return min(n, maximum) if maximum is not None else n
    except (TypeError, ValueError):
        return default

@app.get("/")
def index():
    return render_template("index.html")

@app.get("/health")
def health():
    try:
        rows("SELECT 1")
        return jsonify({"status":"ok","database":"neon"})
    except Exception:
        app.logger.exception("Neon health check failed")
        return jsonify({"status":"error","database":"unavailable"}), 503

@app.get("/api/stats")
def stats():
    try:
        totals = rows("SELECT (SELECT COUNT(*) FROM videos)::bigint AS videos,(SELECT COUNT(*) FROM comments)::bigint AS posts")[0]
        channels = rows("""SELECT v.channel,COUNT(*)::bigint AS posts,
          COUNT(*) FILTER (WHERE c.comment_type='comment')::bigint AS comments,
          COUNT(*) FILTER (WHERE c.comment_type='live_chat')::bigint AS live_chat
          FROM comments c JOIN videos v ON v.video_id=c.video_id
          GROUP BY v.channel ORDER BY posts DESC""")
        return jsonify({**totals,"channels":channels})
    except Exception:
        app.logger.exception("Stats failed")
        return jsonify({"error":"Kunde inte läsa arkivstatistik"}),500

@app.get("/api/channels")
def channels():
    try:
        data=rows("""SELECT v.channel,COUNT(*)::bigint AS n FROM comments c
          JOIN videos v ON v.video_id=c.video_id WHERE v.channel IS NOT NULL
          GROUP BY v.channel ORDER BY n DESC""")
        return jsonify([{"channel":r["channel"],"count":r["n"]} for r in data])
    except Exception:
        app.logger.exception("Channels failed")
        return jsonify({"error":"Databasfel vid hämtning av kanaler"}),500

@app.get("/api/authors")
def authors():
    q=request.args.get("q","").strip()
    channel=request.args.get("channel","all").strip()
    if not q: return jsonify([])
    try:
        if channel and channel!="all":
            data=rows("""SELECT c.author,COUNT(*)::bigint AS n FROM comments c
              JOIN videos v ON v.video_id=c.video_id
              WHERE v.channel=%s AND c.author ILIKE %s GROUP BY c.author ORDER BY n DESC LIMIT 10""",
              (channel,f"%{q}%"))
        else:
            data=rows("""SELECT author,COUNT(*)::bigint AS n FROM comments
              WHERE author ILIKE %s GROUP BY author ORDER BY n DESC LIMIT 10""",(f"%{q}%",))
        return jsonify([{"author":r["author"],"count":r["n"]} for r in data])
    except Exception:
        app.logger.exception("Authors failed")
        return jsonify({"error":"Databasfel vid författarsökning"}),500

@app.get("/api/search")
def search():
    author=request.args.get("author","").strip()
    q=request.args.get("q","").strip()
    channel=request.args.get("channel","all").strip()
    kind=request.args.get("type","all").strip()
    if kind not in VALID_TYPES: kind="all"
    limit=as_int(request.args.get("limit"),50,200)
    offset=as_int(request.args.get("offset"),0)
    if not author and not q: return jsonify({"results":[],"total":0})
    where=[]; params=[]
    if q: where.append("c.search_document @@ plainto_tsquery('simple',%s)"); params.append(q)
    if author: where.append("c.author ILIKE %s"); params.append(f"%{author}%")
    if channel and channel!="all": where.append("v.channel=%s"); params.append(channel)
    if kind!="all": where.append("c.comment_type=%s"); params.append(kind)
    clause=" AND ".join(where)
    try:
        total=rows(f"""SELECT COUNT(*)::bigint AS n FROM comments c
          JOIN videos v ON v.video_id=c.video_id WHERE {clause}""",tuple(params))[0]["n"]
        data=rows(f"""SELECT c.author,c.message,c.offset_ms,c.comment_type,
          v.title,v.upload_date,v.channel,v.video_id FROM comments c
          JOIN videos v ON v.video_id=c.video_id WHERE {clause}
          ORDER BY v.upload_date DESC NULLS LAST,c.offset_ms ASC NULLS LAST,c.id DESC
          LIMIT %s OFFSET %s""",tuple(params+[limit,offset]))
        result=[]
        for r in data:
            sec=int(r["offset_ms"]/1000) if r["offset_ms"] is not None else None
            url=f"https://www.youtube.com/watch?v={r['video_id']}"
            if sec: url+=f"&t={sec}s"
            result.append({"author":r["author"],"message":r["message"],
              "video_title":r["title"],"upload_date":r["upload_date"],
              "comment_type":r["comment_type"],"channel":r["channel"],
              "url":url,"offset_s":sec})
        return jsonify({"results":result,"total":total})
    except Exception:
        app.logger.exception("Search failed")
        return jsonify({"error":"Databasfel vid sökning"}),500

if __name__=="__main__":
    app.run(host="0.0.0.0",port=int(os.environ.get("PORT","5000")),
            debug=os.environ.get("FLASK_DEBUG")=="1")
