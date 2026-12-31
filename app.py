#!/usr/bin/env python3
"""MongoGuard Flask app backed by Neon PostgreSQL."""
import os
import ipaddress
from datetime import datetime, timezone
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from flask import Flask, jsonify, render_template, request

DATABASE_URL = os.environ.get("DATABASE_URL") or os.environ.get("NEON_DATABASE_URL")
VALID_TYPES = {"all", "comment", "live_chat"}
app = Flask(__name__)

# Reuse a small number of database connections across requests. Render currently
# runs one Gunicorn worker with multiple threads, so a modest pool is sufficient.
db_pool = (
    ConnectionPool(
        conninfo=DATABASE_URL,
        min_size=1,
        max_size=5,
        timeout=10,
        kwargs={"row_factory": dict_row, "connect_timeout": 10},
        open=True,
    )
    if DATABASE_URL else None
)


@app.after_request
def log_public_page_visit(response):
    """Log only successful visits to the public HTML page, not API/assets/health checks."""
    if request.method == "GET" and request.path == "/" and response.status_code < 400:
        # Render documents X-Forwarded-For as the client-IP header for
        # requests passing through its edge/load balancers. Prefer the
        # Cloudflare visitor header when present; otherwise parse the first
        # valid address from Render's forwarded chain.
        candidate = request.headers.get("CF-Connecting-IP", "").strip()
        try:
            visitor_ip = str(ipaddress.ip_address(candidate))
        except ValueError:
            visitor_ip = "unknown"
            forwarded = request.headers.get("X-Forwarded-For", "")
            for item in forwarded.split(","):
                try:
                    visitor_ip = str(ipaddress.ip_address(item.strip()))
                    break
                except ValueError:
                    continue
            if visitor_ip == "unknown" and request.remote_addr:
                visitor_ip = request.remote_addr
        visited_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        app.logger.warning("MONGOGUARD_VISIT ip=%s timestamp=%s", visitor_ip, visited_at)
    return response

def rows(sql, params=()):
    if db_pool is None:
        raise RuntimeError("DATABASE_URL saknas; konfigurera Neon-anslutningen i driftmiljön.")
    with db_pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall() if cur.description else []

def as_int(value, default, maximum=None):
    try:
        n = int(value)
        if n < 0: return default
        return min(n, maximum) if maximum is not None else n
    except (TypeError, ValueError):
        return default

@app.get("/")
def index():
    # Keep the initial HTML response independent of Neon. The
    # comment_visibility table is created by migrations/002_comment_visibility.sql.
    return render_template("index.html")

@app.get("/health")
def health():
    # Render uses this endpoint as a process liveness check. Do not make
    # service health depend on Neon availability or wake the database merely
    # because Render is checking whether the web process is alive.
    return jsonify({"status": "ok"})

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


# Full-archive leaderboard. Each term is counted once per message.
_leaderboard_cache = {"created": 0.0, "data": None}
_LEADERBOARD_CACHE_SECONDS = 300

_LEADERBOARD_STOPWORDS = set("""
och att det i en jag du vi ni de dom dem den det som för med till på av är var vara varit
blir blev bli har hade haft ha kan kunde kunna ska skulle vill vilja ville kommer kom komma
går gick gå gör gjorde gjort säger sa sagt tror trodde tycka tycker tänker tänkte vet veta
visste känner kände finns fanns måste borde bör får fick få ger gav ta tog tar ser såg se
hela allt alla alltid aldrig ofta ibland här där då nu när hur vad vem vilken vilket vilka
varför därför han hon hen hans hennes deras sin sitt sina ett flera från över under efter
före igen ju väl typ liksom alltså hej jätte roligt kul mig dig sig min mitt mina din ditt
vår vårt våra denna detta dessa någon några något ingen inget inga upp ner ut sedan redan
väldigt ganska kanske själv själva samma annan andra annat många mest lite liten stora stor
bra fint tack hallå ja nej jo nä mm haha hehe lol omg okej fan jävla jävlar fuck shit
man men människa människor person personer kommentar kommentarer kommentera kommenterar
kommenterat video videon videor kanal kanalen kanaler youtube live chat stream livestream
inte mycket mer också bara eller helt så som här väl nog ju då när vad hur varför därför
hon hans hennes deras våra era deras dem dom dig mig sig honom henne vilka vilken vilket
the a an and or but if then than this that those is are was were be been to of on with from
at by as it you we they he she them his her our your not no yes have has had do does did
""".split())

_LEADERBOARD_SQL = """
WITH terms AS (
  SELECT DISTINCT c.id, lower(t.token) AS term
  FROM comments c
  CROSS JOIN LATERAL regexp_split_to_table(
    c.message, '[^[:alnum:]åäö]+'
  ) AS t(token)
  WHERE t.token <> ''
    AND length(t.token) >= 3
    AND lower(t.token) <> ALL(%s)
),
counts AS (
  SELECT term, COUNT(*)::bigint AS count
  FROM terms
  GROUP BY term
)
SELECT term, count
FROM counts
ORDER BY count DESC, term ASC
LIMIT 10
"""

@app.get("/api/leaderboard")
def leaderboard():
    import time
    try:
        now = time.time()
        excluded = set(_LEADERBOARD_STOPWORDS)
        excluded.update(
            x.strip().casefold()
            for x in request.args.get("exclude", "").split(",")
            if x.strip()
        )
        stopwords = sorted(excluded)

        cached = _leaderboard_cache["data"]
        if (
            cached
            and now - _leaderboard_cache["created"] < _LEADERBOARD_CACHE_SECONDS
            and cached["exclude"] == stopwords
        ):
            return jsonify(cached["payload"])

        if db_pool is None:
            raise RuntimeError("DATABASE_URL saknas")
        with db_pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = '120000ms'")
                cur.execute("SELECT COUNT(*)::int AS n FROM videos")
                video_count = cur.fetchone()["n"]
                cur.execute(_LEADERBOARD_SQL, (stopwords,))
                ranked = cur.fetchall()

        payload = {
            "videos": video_count,
            "terms": [
                {"term": row["term"], "count": int(row["count"])}
                for row in ranked
            ],
        }
        _leaderboard_cache.update({
            "created": time.time(),
            "data": {"exclude": stopwords, "payload": payload},
        })
        return jsonify(payload)
    except Exception:
        app.logger.exception("Leaderboard failed")
        return jsonify({"error": "Kunde inte skapa topplistan"}), 500


@app.get("/api/leaderboard/lookup")
def leaderboard_lookup():
    phrase = request.args.get("q", "").strip().casefold()
    if not phrase:
        return jsonify({"term": "", "count": 0, "rank": None})
    try:
        import re
        words = re.findall(r"[\wåäö]+", phrase, flags=re.UNICODE)
        normalized = " ".join(words)
        if not words:
            return jsonify({"term": phrase, "count": 0, "rank": None})
        # Treat spaces, punctuation and line breaks as separators between phrase words.
        escaped_words = [re.escape(word) for word in words]
        body = r"[^[:alnum:]_]+".join(escaped_words)
        pattern = r"(^|[^[:alnum:]_])" + body + r"([^[:alnum:]_]|$)"
        if db_pool is None:
            raise RuntimeError("DATABASE_URL saknas")
        with db_pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = '120000ms'")
                cur.execute(
                    "SELECT COUNT(DISTINCT id)::bigint AS n FROM comments WHERE message ~* %s",
                    (pattern,),
                )
                count = int(cur.fetchone()["n"])
        return jsonify({"term": normalized, "count": count, "rank": None})
    except Exception:
        app.logger.exception("Leaderboard phrase lookup failed")
        return jsonify({"error": "Kunde inte söka efter frasen"}), 500


@app.get("/api/search")
def search():
    author=request.args.get("author","").strip()
    q=request.args.get("q","").strip()
    channel=request.args.get("channel","all").strip()
    kind=request.args.get("type","all").strip()
    status=request.args.get("status","all").strip()
    sort=request.args.get("sort","newest").strip()
    if sort not in {"newest","oldest"}: sort="newest"
    if kind not in VALID_TYPES: kind="all"
    if status not in {"all","deleted"}: status="all"
    limit=as_int(request.args.get("limit"),50,200)
    offset=as_int(request.args.get("offset"),0)
    if not author and not q and status!="deleted": return jsonify({"results":[],"total":0})
    where=[]; params=[]
    if q: where.append("c.search_document @@ plainto_tsquery('simple',%s)"); params.append(q)
    if author: where.append("c.author ILIKE %s"); params.append(f"%{author}%")
    if channel and channel!="all": where.append("v.channel=%s"); params.append(channel)
    if kind!="all": where.append("c.comment_type=%s"); params.append(kind)
    if status=="deleted":
        where.append("c.comment_type='comment' AND EXISTS (SELECT 1 FROM comment_visibility cv WHERE cv.comment_id=c.id AND cv.missing_scan_count>=3)")
    clause=" AND ".join(where)
    try:
        total=rows(f"""SELECT COUNT(*)::bigint AS n FROM comments c
          JOIN videos v ON v.video_id=c.video_id WHERE {clause}""",tuple(params))[0]["n"]
        sort_dir = "DESC" if sort == "newest" else "ASC"
        data=rows(f"""SELECT c.id,c.author,c.message,c.offset_ms,c.comment_type,
          v.title,v.upload_date,v.channel,v.video_id,c.comment_created_at,
          cv.missing_scan_count,cv.first_missing_at,cv.last_missing_at,
          EXISTS (SELECT 1 FROM comment_visibility cv2 WHERE cv2.comment_id=c.id AND cv2.missing_scan_count>=3) AS is_deleted
          FROM comments c
          JOIN videos v ON v.video_id=c.video_id
          LEFT JOIN comment_visibility cv ON cv.comment_id=c.id WHERE {clause}
          ORDER BY CASE WHEN c.comment_created_at IS NULL THEN 1 ELSE 0 END ASC,
          c.comment_created_at {sort_dir} NULLS LAST,
          v.upload_date {sort_dir} NULLS LAST,c.id {sort_dir}
          LIMIT %s OFFSET %s""",tuple(params+[limit,offset]))
        result=[]
        for r in data:
            sec=int(r["offset_ms"]/1000) if r["offset_ms"] is not None else None
            url=f"https://www.youtube.com/watch?v={r['video_id']}"
            if sec: url+=f"&t={sec}s"
            result.append({"author":r["author"],"message":r["message"],
              "video_title":r["title"],"upload_date":r["upload_date"],
              "comment_created_at":r["comment_created_at"].isoformat() if r["comment_created_at"] else None,
              "comment_type":r["comment_type"],"channel":r["channel"],
              "url":url,"offset_s":sec,"is_deleted":bool(r["is_deleted"]),
              "missing_scan_count":r["missing_scan_count"],
              "first_missing_at":r["first_missing_at"].isoformat() if r["first_missing_at"] else None,
              "last_missing_at":r["last_missing_at"].isoformat() if r["last_missing_at"] else None})
        return jsonify({"results":result,"total":total})
    except Exception:
        app.logger.exception("Search failed")
        return jsonify({"error":"Databasfel vid sökning"}),500

if __name__=="__main__":
    app.run(host="0.0.0.0",port=int(os.environ.get("PORT","5000")),
            debug=os.environ.get("FLASK_DEBUG")=="1")
