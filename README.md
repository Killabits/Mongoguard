# MongoGuard

MongoGuard is a searchable archive of YouTube comments and live-chat messages.

## Current application

This repository starts from the existing Flask application and mobile-friendly Swedish search interface. It supports:

- Search by author and full-text query (SQLite FTS5)
- Channel and message-type filters
- Author autocomplete
- YouTube links with playback offsets where available
- Pagination, selection, text copy, and PNG export

## Local setup

```bash
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\\Scripts\\activate
pip install -r requirements.txt
```

Place the existing SQLite database (`banjo.db` or `Banjo.db`) beside `app.py`, then run:

```bash
python app.py
```

The app listens on port 5000. The database is opened read-only by the web application.

## Important data rule

Do not commit the production database, raw YouTube exports, credentials, or `.env` files. The database is intentionally excluded by `.gitignore`.

## Deployment status

This is the initial application baseline. Hosted database migration, automated incremental collection, scheduled updates, and a secure manual update workflow are not configured yet. Those will be added in separate, testable steps without overwriting the original database.
