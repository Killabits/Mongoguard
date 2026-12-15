# Import rules and safeguards

The importer in `scripts/auto_update_banjo.py` is a draft based on the user-supplied script. It has **not** been run against the production database or YouTube.

## Sources
- Channels: MotVikten, ANJO1, CarlFredrikAlexanderRask.
- Scan both `/videos` and `/streams` tabs.
- Import regular YouTube comments and `live_chat` replay subtitles when available. This includes archived livestreams and premieres where YouTube exposes a replay.

## Emoji filtering
- Remove emoji characters and emoji shortcodes from all messages.
- If nothing remains after emoji removal and whitespace trimming, discard the entire message.
- If ordinary text remains, preserve it, including punctuation and non-emoji symbols.
- Apply the same rule to regular comments and live-chat messages.

## Safety
- Never run against production until tested on a copy of `banjo.db`.
- Keep the original database backed up and unchanged during migration tests.
- Do not commit the database, raw exports, cookies, or credentials.
- Do not manually insert into `comments_fts`: the production database has an INSERT trigger maintaining FTS5. Rebuild FTS after import as a consistency safeguard.
- Do not deduplicate repeated live-chat text based only on author/message/offset; repeated messages may be legitimate.

## Known limitations to resolve before production
- The current schema has no stable source comment ID, so reliable cross-run deduplication for partial retries is not yet possible.
- Playlist discovery is capped by `MONGOGUARD_PLAYLIST_LIMIT` (default 100). A longer gap between runs may require a larger limit or full pagination.
- The importer is not yet wired to a scheduler, manual update button, PostgreSQL, or deployment service.
- YouTube availability and yt-dlp extraction support vary; unavailable videos and disabled chat cannot be recovered.

## Verification status
This script and its behavior require staging tests before production use.
