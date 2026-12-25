# MongoGuard import rules and safeguards

The importer in `scripts/auto_update_banjo.py` is an append-only importer. It has **not** been run against the production database or YouTube.

## Collection scope
- Channels: MotVikten, ANJO1, CarlFredrikAlexanderRask.
- Discover all entries from both `/videos` and `/streams`; do not cap discovery to the latest 100 uploads.
- Only import videos with upload date 2024-01-01 or later.
- Every run prioritizes the two newest already-archived videos per channel, so those six videos are checked on each scheduled run. It also processes up to `MONGOGUARD_RESCAN_BATCH` older videos per channel in a rotating batch, plus newly discovered uploads (up to that batch size). The production workflow sets `MONGOGUARD_RESCAN_BATCH=2`.
- yt-dlp retrieves regular comments and requests available `live_chat` replay subtitles. A replay is only available when YouTube exposes it.

## Permanent archive behavior
- The importer never issues DELETE statements against archived comments.
- Existing rows are not overwritten or removed when YouTube no longer returns them.
- New rows are appended. Video metadata flags are only promoted to true when new data arrives.
- A SQLite backup is made before any apply run.
- Apply mode is opt-in: the script is dry-run by default. To write to a database, set `MONGOGUARD_APPLY=1`.
- Set `MONGOGUARD_DB` to the exact database path. Test against a copy first.

## Identity and deduplication
- Adds nullable `comments.source_comment_id` and a partial unique index on (video_id, comment_type, source_comment_id).
- Uses YouTube comment IDs and live-chat renderer IDs when yt-dlp exposes them. These IDs make retries idempotent.
- Existing rows have no source IDs. On the first re-scan, a multiset match of author, message and offset is used to avoid re-importing matching legacy rows. This is a migration bridge, not a perfect identity system: two genuinely distinct messages with identical author/text/offset can be ambiguous if the source does not expose IDs.
- When a source ID is absent, the importer preserves the item rather than using a broad author/text dedupe that could erase legitimate repeated messages.

## Emoji filtering
- Remove emoji characters and emoji shortcodes from regular comments and live chat.
- If nothing remains after emoji removal and whitespace trimming, discard the message.
- If ordinary text remains, preserve it, including punctuation and non-emoji symbols.

## FTS
- Do not manually insert into `comments_fts`; the production database has an INSERT trigger maintaining FTS5.
- Rebuild and optimize FTS after an apply run as a consistency safeguard.

## Known limitations / deployment status
- The importer is not connected to a scheduler, manual update button, hosted database, or production service.
- The two newest archived videos per channel are re-scanned on every run. Older videos are re-scanned in rotating batches; with the production batch size of 2 and a 15-minute schedule, the older archive is covered progressively over multiple runs.
- YouTube may not expose all comments, replies, or live-chat replays. Content deleted before MongoGuard first archives it cannot be recovered.
- Do not commit `banjo.db`, raw exports, cookies, or credentials.
- No production import has been started.

## Test
Run `python -m unittest discover -s tests -v` after installing `requirements.txt`.
