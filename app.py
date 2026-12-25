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


# Small process-local cache avoids repeating the full archive scan on every visit.
_leaderboard_cache = {"created": 0.0, "data": None}
_LEADERBOARD_CACHE_SECONDS = 300

@app.get("/api/leaderboard")
def leaderboard():
    """Rank words and phrases by unique messages across the complete archive."""
    import re
    import time
    try:
        now = time.time()
        lookup = request.args.get("lookup", "").strip().casefold()
        custom = request.args.get("exclude", "")
        excluded = set("""och att det i en jag du vi ni de dom den som för med till på av är var har hade kan ska skulle inte men om så eller också bara mycket mer mindre här där då när hur vad vem vilken vilket och han hon hans hennes deras sin sitt sina ett flera alla från över under efter före igen ju väl typ liksom alltså hej jätte roligt kul få får fick man mig dig sig min mitt mina din ditt dina vår vårt våra era ert deras denna detta dessa sådant sådana någon några något ingen inget inga härifrån därifrån upp ner ut in då nu sedan redan också väl nog ju väl bara väl typ alltså asså ba liksom typiskt väldigt ganska kanske måste borde ska skulle blir blev vara varit är var har hade haft gör gjorde gjort säger sa sägerna säger väl sådär sånt såna sådant hela själv själva samma annan andra annat mycket många mest mindre lite liten stora stor bra fint kul roligt trevligt tack tackar hej hallå godmorgon godnatt ja nej jo nä mm mmm haha hahaha hehe lol omg ok okej okej då typ va väl fan jävla jävlar fuck shit damn the a an and or but if then than this that those is are was were be been to of in on for with from at by as it you we they he she them his her our your""".split())
        excluded.update(part.strip().casefold() for part in custom.split(",") if part.strip())
        cache_key = tuple(sorted(excluded))
        cached = _leaderboard_cache["data"]
        if cached and now - _leaderboard_cache["created"] < _LEADERBOARD_CACHE_SECONDS and cached.get("exclude_key") == cache_key:
            data = dict(cached["payload"])
            if lookup:
                all_counts = cached["all_counts"]
                count = all_counts.get(lookup, 0)
                data["lookup"] = {"term": lookup, "count": count,
                    "rank": cached["ranks"].get(lookup)}
            else:
                data["lookup"] = None
            return jsonify(data)

        token_pattern = re.compile(r"[A-Za-zÅÄÖåäö][A-Za-zÅÄÖåäö0-9_-]*")
        def terms_for(message):
            tokens = [t.casefold() for t in token_pattern.findall(message or "")]
            found = set()
            for token in tokens:
                if len(token) >= 3 and token not in excluded:
                    found.add(token)
            for size in (2, 3, 4):
                for pos in range(len(tokens) - size + 1):
                    phrase_tokens = tokens[pos:pos + size]
                    if any(len(t) < 2 for t in phrase_tokens):
                        continue
                    phrase = " ".join(phrase_tokens)
                    if phrase not in excluded and not all(t in excluded for t in phrase_tokens):
                        found.add(phrase)
            return found

        if not DATABASE_URL:
            raise RuntimeError("DATABASE_URL saknas")
        with psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=10) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*)::int AS n FROM videos")
                video_count = cur.fetchone()["n"]

            # First pass: bounded frequent-term candidate discovery. This prevents
            # millions of rare phrases from exhausting the web service's memory.
            candidates = {}
            capacity = 50000
            with conn.cursor(name="leaderboard_candidates", row_factory=dict_row) as cur:
                cur.execute("SELECT message FROM comments WHERE message IS NOT NULL AND BTRIM(message) <> ''")
                while True:
                    batch = cur.fetchmany(3000)
                    if not batch:
                        break
                    for row in batch:
                        for term in terms_for(row["message"]):
                            if term in candidates:
                                candidates[term] += 1
                            elif len(candidates) < capacity:
                                candidates[term] = 1
                            else:
                                # Misra-Gries decrement, bounded by candidate capacity.
                                for key in list(candidates):
                                    value = candidates[key] - 1
                                    if value <= 0:
                                        del candidates[key]
                                    else:
                                        candidates[key] = value

            # Second pass: exact counts for candidates, plus the requested lookup term.
            exact = {term: 0 for term in candidates}
            if lookup:
                exact.setdefault(lookup, 0)
            with conn.cursor(name="leaderboard_exact", row_factory=dict_row) as cur:
                cur.execute("SELECT message FROM comments WHERE message IS NOT NULL AND BTRIM(message) <> ''")
                while True:
                    batch = cur.fetchmany(3000)
                    if not batch:
                        break
                    for row in batch:
                        for term in terms_for(row["message"]):
                            if term in exact:
                                exact[term] += 1

        ranked = sorted(((term, count) for term, count in exact.items() if term in candidates),
                        key=lambda item: (-item[1], item[0]))
        terms = [{"term": term, "count": count} for term, count in ranked[:10]]
        ranks = {term: rank for rank, (term, _) in enumerate(ranked, 1)}
        lookups = {}
        for term, count in exact.items():
            if term == lookup:
                lookups[term] = {"term": term, "count": count, "rank": ranks.get(term)}
        payload = {"videos": video_count, "terms": terms, "excluded_count": len(excluded)}
        _leaderboard_cache.update({"created": time.time(), "data": {
            "exclude_key": cache_key, "payload": payload,
            "all_counts": exact, "ranks": ranks
        }})
        result = dict(payload)
        result["lookup"] = lookups.get(lookup) if lookup else None
        if lookup and result["lookup"] is None:
            result["lookup"] = {"term": lookup, "count": 0, "rank": None}
        return jsonify(result)
    except Exception:
        app.logger.exception("Leaderboard failed")
        return jsonify({"error": "Kunde inte skapa topplistan"}), 500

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
