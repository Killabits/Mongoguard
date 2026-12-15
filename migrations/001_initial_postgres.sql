-- MongoGuard PostgreSQL schema
-- Apply first to a non-production Neon branch and verify before production.
CREATE TABLE videos (
  video_id TEXT PRIMARY KEY,
  title TEXT,
  upload_date TEXT,
  had_comments BOOLEAN NOT NULL DEFAULT FALSE,
  had_live_chat BOOLEAN NOT NULL DEFAULT FALSE,
  url TEXT,
  channel TEXT
);

CREATE TABLE comments (
  id BIGINT PRIMARY KEY,
  video_id TEXT NOT NULL REFERENCES videos(video_id),
  author TEXT,
  author_channel_id TEXT,
  message TEXT NOT NULL,
  offset_ms BIGINT,
  like_count INTEGER NOT NULL DEFAULT 0,
  comment_type TEXT NOT NULL CHECK (comment_type IN ('comment','live_chat')),
  source_comment_id TEXT,
  search_document TSVECTOR GENERATED ALWAYS AS (
    to_tsvector('simple', coalesce(author,'') || ' ' || coalesce(message,''))
  ) STORED
);

CREATE INDEX comments_video_id_idx ON comments(video_id);
CREATE INDEX comments_type_idx ON comments(comment_type);
CREATE INDEX comments_search_idx ON comments USING GIN(search_document);
CREATE UNIQUE INDEX comments_source_id_unique
  ON comments(video_id, comment_type, source_comment_id)
  WHERE source_comment_id IS NOT NULL;

CREATE TABLE import_state (
  channel TEXT PRIMARY KEY,
  last_video_scan_at TIMESTAMPTZ,
  last_success_at TIMESTAMPTZ,
  next_video_offset INTEGER NOT NULL DEFAULT 0,
  last_error TEXT
);

CREATE TABLE update_runs (
  id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  finished_at TIMESTAMPTZ,
  status TEXT NOT NULL CHECK (status IN ('running','success','partial','failed')),
  videos_scanned INTEGER NOT NULL DEFAULT 0,
  videos_added INTEGER NOT NULL DEFAULT 0,
  comments_added INTEGER NOT NULL DEFAULT 0,
  error_message TEXT
);
