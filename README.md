# MongoGuard

MongoGuard is a searchable archive of YouTube comments and live-chat messages.

## Neon-backed application

The Flask search API now reads from the Neon PostgreSQL archive. The existing Swedish mobile-friendly interface is retained.

### Required environment

Set `DATABASE_URL` to the Neon PostgreSQL connection string (pooled or direct connection, with SSL enabled). Do not commit the value to Git.

Install and run:

```bash
pip install -r requirements.txt
gunicorn app:app
```

The host must provide outbound PostgreSQL connectivity to the Neon endpoint. The `/health` endpoint verifies the database connection; `/api/stats` returns archive totals.

### API

- `GET /api/channels` — channel filters and counts
- `GET /api/authors?q=...` — author autocomplete
- `GET /api/search?q=...` — full-text search
- `GET /api/search?author=...` — author search
- Optional filters: `channel`, `type=comment|live_chat`, `limit`, `offset`

Full-text queries use the existing PostgreSQL `search_document` GIN index.

## Importer and scheduling

The historical archive is stored in Neon. The existing importer in `scripts/auto_update_banjo.py` is a SQLite importer and is **not** a Neon-compatible scheduled worker. Do not schedule it against the production archive or point it at a disposable SQLite database and assume it updates Neon.

Automated incremental ingestion still requires a Neon-aware worker and a securely configured runtime secret. No credentials are stored in this repository. Restricted/member-only and age-gated videos may be skipped; public accessible videos should continue to be eligible.

## Data safety

- The archive is append-only; do not delete existing comments or live-chat rows.
- Never commit database files, YouTube exports, credentials, or `.env` files.
- Keep the original SQLite archive as a separate backup until the hosted Neon application is verified.
