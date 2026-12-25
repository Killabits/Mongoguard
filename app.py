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
    rows("""CREATE TABLE IF NOT EXISTS comment_visibility (
      comment_id BIGINT PRIMARY KEY REFERENCES comments(id) ON DELETE CASCADE,
      missing_scan_count INTEGER NOT NULL DEFAULT 0,
      first_missing_at TIMESTAMPTZ,
      last_missing_at TIMESTAMPTZ,
      updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )""")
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
WITH tokenized AS (
  SELECT c.id, array_agg(lower(t.token) ORDER BY t.ord) AS tokens
  FROM comments c
  CROSS JOIN LATERAL regexp_split_to_table(
    c.message, '[^[:alnum:]åäö]+'
  ) WITH ORDINALITY AS t(token, ord)
  WHERE t.token <> ''
  GROUP BY c.id
),
terms AS (
  SELECT DISTINCT tok.id, generated.term
  FROM tokenized tok
  CROSS JOIN LATERAL (
    SELECT tok.tokens[i] AS term
      FROM generate_series(1, cardinality(tok.tokens)) AS g(i)
    UNION ALL
    SELECT array_to_string(tok.tokens[i:i+1], ' ')
      FROM generate_series(1, cardinality(tok.tokens)-1) AS g(i)
    UNION ALL
    SELECT array_to_string(tok.tokens[i:i+2], ' ')
      FROM generate_series(1, cardinality(tok.tokens)-2) AS g(i)
    UNION ALL
    SELECT array_to_string(tok.tokens[i:i+3], ' ')
      FROM generate_series(1, cardinality(tok.tokens)-3) AS g(i)
  ) AS generated
  WHERE
    (position(' ' IN generated.term) = 0
      AND length(generated.term) >= 3
      AND generated.term <> ALL(%s))
    OR
    (position(' ' IN generated.term) > 0
      AND EXISTS (
        SELECT 1
        FROM unnest(string_to_array(generated.term, ' ')) AS part
        WHERE length(part) >= 3 AND part <> ALL(%s)
      ))
),
counts AS (
  SELECT term, COUNT(*)::bigint AS count
  FROM terms
  GROUP BY term
),
ranked AS (
  SELECT term, count,
    ROW_NUMBER() OVER (ORDER BY count DESC, term ASC) AS rank
  FROM counts
)
SELECT term, count, rank
FROM ranked
ORDER BY rank
"""

@app.get("/api/leaderboard")
def leaderboard():
    import re
    import time

    try:
        now = time.time()
        lookup = request.args.get("lookup", "").strip().casefold()
        normalized_lookup = " ".join(re.findall(r"[\\wåäö]+", lookup, flags=re.UNICODE))
        custom = request.args.get("exclude", "")
        excluded = set(_LEADERBOARD_STOPWORDS)
        excluded.update(x.strip().casefold() for x in custom.split(",") if x.strip())
        stopwords = sorted(excluded)

        cache = _leaderboard_cache["data"]
        cache_valid = (
            cache
            and now - _leaderboard_cache["created"] < _LEADERBOARD_CACHE_SECONDS
            and cache["exclude"] == stopwords
        )
        if cache_valid:
            payload = dict(cache["payload"])
            payload["lookup"] = None
            if normalized_lookup:
                payload["lookup"] = cache["lookups"].get(normalized_lookup)
                if payload["lookup"] is None:
                    payload["lookup"] = {"term": normalized_lookup, "count": 0, "rank": None}
            return jsonify(payload)

        if not DATABASE_URL:
            raise RuntimeError("DATABASE_URL saknas")
        with psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=10) as conn:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = '90000ms'")
                cur.execute("SELECT COUNT(*)::int AS n FROM videos")
                video_count = cur.fetchone()["n"]
                cur.execute(_LEADERBOARD_SQL, (stopwords, stopwords))
                ranked = cur.fetchall()

        lookups = {
            row["term"]: {
                "term": row["term"],
                "count": int(row["count"]),
                "rank": int(row["rank"])
            }
            for row in ranked
        }
        terms = [
            {"term": row["term"], "count": int(row["count"])}
            for row in ranked[:10]
        ]
        lookup_result = lookups.get(normalized_lookup) if normalized_lookup else None
        if normalized_lookup and lookup_result is None:
            lookup_result = {"term": normalized_lookup, "count": 0, "rank": None}

        payload = {"videos": video_count, "terms": terms, "lookup": lookup_result}
        _leaderboard_cache.update({
            "created": time.time(),
            "data": {
                "exclude": stopwords,
                "payload": {"videos": video_count, "terms": terms, "lookup": None},
                "lookups": lookups
            }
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
        normalized = " ".join(re.findall(r"[\\wåäö]+", phrase, flags=re.UNICODE))
        if not normalized:
            return jsonify({"term": phrase, "count": 0, "rank": None})
        excluded = set(_LEADERBOARD_STOPWORDS)
        excluded.update(x.strip().casefold() for x in request.args.get("exclude", "").split(",") if x.strip())
        stopwords = sorted(excluded)
        with psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=10) as conn:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = '90000ms'")
                cur.execute(_LEADERBOARD_SQL, (stopwords, stopwords))
                for row in cur:
                    if row["term"] == normalized:
                        return jsonify({
                            "term": normalized,
                            "count": int(row["count"]),
                            "rank": int(row["rank"])
                        })
        return jsonify({"term": normalized, "count": 0, "rank": None})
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
        data=rows(f"""SELECT c.id,c.author,c.message,c.offset_ms,c.comment_type,
          v.title,v.upload_date,v.channel,v.video_id,
          EXISTS (SELECT 1 FROM comment_visibility cv WHERE cv.comment_id=c.id AND cv.missing_scan_count>=3) AS is_deleted
          FROM comments c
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
              "url":url,"offset_s":sec,"is_deleted":bool(r["is_deleted"])})
        return jsonify({"results":result,"total":total})
    except Exception:
        app.logger.exception("Search failed")
        return jsonify({"error":"Databasfel vid sökning"}),500

if __name__=="__main__":
    app.run(host="0.0.0.0",port=int(os.environ.get("PORT","5000")),
            debug=os.environ.get("FLASK_DEBUG")=="1")
