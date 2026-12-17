# MongoGuard

MongoGuard is a searchable archive of YouTube comments and live-chat messages.

## Neon-backed application

The Flask search API reads from the Neon PostgreSQL archive. The existing Swedish mobile-friendly interface is retained.

Set `DATABASE_URL` to the Neon PostgreSQL connection string (SSL enabled) in the hosting environment. Never commit it to Git.

Install and run:

```bash
pip install -r requirements.txt
gunicorn app:app
```

The `/health` endpoint verifies the database connection; `/api/stats` returns archive totals.

### API

- `GET /api/channels` — channel filters and counts
- `GET /api/authors?q=...` — author autocomplete
- `GET /api/search?q=...` — full-text search
- `GET /api/search?author=...` — author search
- Optional filters: `channel`, `type=comment|live_chat`, `limit`, `offset`

Full-text queries use the existing PostgreSQL `search_document` GIN index.

## Automatic incremental importer

`scripts/import_neon.py` is the Neon/PostgreSQL importer. It:
- discovers public videos and streams from the three configured channels;
- imports accessible comments and available live-chat replay;
- skips emoji-only/empty messages and removes emoji from mixed messages;
- uses stable source IDs and a PostgreSQL uniqueness constraint to avoid repeat inserts;
- keeps the archive append-only and never deletes existing rows;
- rotates through older archived videos in batches, so later comments/chat can be picked up;
- uses a PostgreSQL advisory lock and records each run in `mongoguard_import_runs`.

The GitHub Actions workflow `.github/workflows/neon-import.yml` is configured for every 15 minutes and manual runs. It requires two repository Actions secrets:

1. Open the repository **Settings → Secrets and variables → Actions**.
2. Create `DATABASE_URL` with the Neon PostgreSQL connection string (SSL enabled).
3. Create `YOUTUBE_COOKIES` with a YouTube session cookie export in Netscape format, if authenticated access is needed for the channels.

Both values are read only by the workflow and must never be committed to Git. If either required secret is missing, the importer exits with an explicit error.

The connection string is a secret and must not be added to source files, commits, or chat messages. The workflow runs on GitHub-hosted runners; for a public repository, standard GitHub-hosted runner usage is generally included at no charge within GitHub's usage limits.

Restricted/member-only and age-gated videos may be skipped. The importer only collects content that yt-dlp can access without bypassing account restrictions.

## Data safety

- The archive is append-only; do not delete existing comments or live-chat rows.
- Never commit database files, YouTube exports, credentials, or `.env` files.
- Keep the original SQLite archive as a separate backup until the hosted Neon application is verified.

## Deploy the web app to Google Cloud Run

The workflow `.github/workflows/deploy-cloud-run.yml` deploys the Flask app to Cloud Run in `europe-north1` (Stockholm) when app files change on `main`, or when manually started. It uses scale-to-zero, 512 MiB RAM, and a maximum of two instances.

One-time Google Cloud setup is required:

1. Create/select a Google Cloud project and attach a billing account. Enable **Cloud Run**, **Cloud Build**, **Artifact Registry**, and **Secret Manager** APIs.
2. In Secret Manager, create a secret named `DATABASE_URL` containing the Neon connection string. Grant the Cloud Run runtime service account (usually `PROJECT_NUMBER-compute@developer.gserviceaccount.com`) **Secret Manager Secret Accessor** on that secret.
3. Create a deployment service account for GitHub Actions. Grant it **Cloud Run Admin**, **Cloud Run Source Developer**, and **Service Account User** on the project. Grant the Cloud Build service account **Cloud Run Builder**.
4. Create a JSON key for the deployment service account and add these GitHub repository Actions secrets under **Settings → Secrets and variables → Actions**:
   - `GCP_PROJECT_ID`: the Google Cloud project ID.
   - `GCP_SA_KEY`: the full JSON key contents.
5. Run **Actions → Deploy MongoGuard to Google Cloud Run → Run workflow**.

Do not put the Neon connection string in GitHub or source code; it belongs in Google Secret Manager. Do not share the service-account key in chat or commit it to the repository.

### Cost note

Cloud Run has a monthly free usage allowance and scales to zero, but Google Cloud requires billing to be enabled. Cloud Build, Artifact Registry storage, network egress, and usage beyond free allowances can still incur charges. A zero-cost month is possible for light use, not guaranteed. Set a small budget alert in Google Cloud Billing before deploying.
