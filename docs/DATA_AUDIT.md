# MongoGuard data audit

Audit date: 2026-12-15

## Source database inspected

The source file was inspected read-only. No changes were made to the original database.

- File size: 91,275,264 bytes (about 87 MiB)
- SQLite integrity check: `ok`
- Tables: `videos`, `comments`, `comments_fts` plus SQLite FTS5 support tables
- Videos: 833
- Comments and live-chat messages: 353,662
- Date range in `videos.upload_date`: 2024-01-01 through 2026-12-10
- Foreign-key check: no violations
- FTS5 integrity check: passed on a temporary copy of the database

## Counts by channel

| Channel | Videos | Messages |
|---|---:|---:|
| ANJO1 | 288 | 176,045 |
| CarlFredrikAlexanderRask | 445 | 120,931 |
| MotVikten | 100 | 56,686 |
| **Total** | **833** | **353,662** |

## Counts by message type

| Type | Rows |
|---|---:|
| comment | 174,486 |
| live_chat | 179,176 |
| **Total** | **353,662** |

## Current schema

### `videos`

- `video_id` TEXT PRIMARY KEY
- `title` TEXT
- `upload_date` TEXT (YYYYMMDD)
- `had_comments` INTEGER DEFAULT 0
- `had_live_chat` INTEGER DEFAULT 0
- `url` TEXT
- `channel` TEXT

### `comments`

- `id` INTEGER PRIMARY KEY AUTOINCREMENT
- `video_id` TEXT (references `videos.video_id`)
- `author` TEXT
- `author_channel_id` TEXT
- `message` TEXT
- `offset_ms` INTEGER
- `like_count` INTEGER
- `comment_type` TEXT (`comment` or `live_chat`)

### Full-text search

`comments_fts` is an FTS5 external-content table indexing `author` and `message`, with `comments.id` as its rowid. The database has an `AFTER INSERT` trigger that adds new comments to FTS. A consistency check on a temporary copy passed.

## Data-quality observations

- No duplicate video IDs.
- Nine duplicate message signatures were found when grouping by video, author, message, offset and type. These are all live-chat rows with no offset recorded in the sample. They may be legitimate repeated chat messages; do not deduplicate them without reviewing the original importer/source IDs.
- `author_channel_id` is NULL on 41,229 rows.
- `message` is an empty string on one row.
- The database uses SQLite journal mode `delete`.

## Importer and migration status

The repository currently contains the Flask app and frontend, but no downloader/importer script or raw YouTube export files were present in the inspected repository or current file set. Therefore the ingestion logic, source identifiers, deduplication policy, and incremental-update behavior have **not** yet been verified.

Do not build or run a production importer, alter the original SQLite file, or migrate to PostgreSQL until the current import script (and preferably one representative raw export) has been reviewed.

## Safe next steps

1. Recover and review the exact current `yt-dlp` / Python import script.
2. Identify stable source IDs for comments and live-chat messages. The current schema does not store a source comment ID.
3. Define a lossless staging/import strategy and test it against a copy of this database.
4. Only then implement incremental collection and any PostgreSQL migration.

The original database remains unchanged.
