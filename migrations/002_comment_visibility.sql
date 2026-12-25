-- Tracks comments that disappear from YouTube without deleting archive rows.
CREATE TABLE IF NOT EXISTS comment_visibility (
  comment_id BIGINT PRIMARY KEY REFERENCES comments(id) ON DELETE CASCADE,
  missing_scan_count INTEGER NOT NULL DEFAULT 0,
  first_missing_at TIMESTAMPTZ,
  last_missing_at TIMESTAMPTZ,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
