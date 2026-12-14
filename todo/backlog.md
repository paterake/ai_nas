# NAS media cleanup — backlog

Continuity notes for the `video` share cleanup. Script: `nas_media_cleanup.py`
(`uv run nas_media_cleanup.py <subcommand>`; pipeline `scan → enrich → report →
tidy → move → purge`). Runtime data lives in the dataplane at
`~/Documents/__ai/ai_nas/`.

## Current state

- Film folders tidied: release junk stripped, film + subtitles kept.
- 212 low-rated films purged (~398 GB).
- The library sits directly at the share root, `~/mnt/video/<Genre>/` — the old
  category folders and the `Genres/` parent level were both removed:
  - 597 films in 16 real genre folders, **436 in `_Unknown`** (the deferred +
    not_found batch).
- The 5 unsorted leftovers and 4 orphan subtitles were removed by hand.

## Blocked: OMDb daily quota

The free tier is 1,000 lookups/day and resets at 00:00 UTC (≈ 08:00 Shanghai).
`enrich` returns "Request limit reached!" until then; quota errors are correctly
NOT cached, so failed titles retry on a later run.

## Next round (run after the quota resets)

1. `_Unknown` re-home: `scan --source ~/mnt/video/_Unknown` → `enrich` (cache
   reuse + the 250 deferred) → `report` → `purge` any new low-rated → `move
   --source ~/mnt/video --dest ~/mnt/video`.
   - Gotcha: `move --source` must be the share root (`~/mnt/video`), not
     `_Unknown`, otherwise the unit logic treats a film folder as a loose file.
2. Re-run `tidy`.

## Open issues

### 1. `_Unknown` films need re-homing (436)
Not yet in a genre folder (250 deferred + 197 not_found + a few with no genre).
Resolve after the top-up.

### 2. Wrong OMDb matches
OMDb title search sometimes returns the wrong entry, leaving a blank IMDb/RT and
a wrong genre:
- `Gosford Park (2001)` matched `The Authenticity of Gosford Park`
- `John Wick 3` matched series `John Wick 3: Truth Serum`
- `The Amazing Spiderman` matched `The Amazing Spiderman 2 Webb Cut`
Consider preferring the exact-title/movie-type hit and skipping short/series hits.

### 3. 197 titles not found on OMDb
Mostly parses like `Indiana Jones And The Raiders Of The Lost Ark` and
`Harry Potter and the Sorcerers Stone`. Could improve with a colon/article-
normalised retry or a manual override list.

### 4. `tidy` keeps non-video side files
`tidy` strips `.nfo/.txt/.exe` and promo videos but keeps images and folders:
cover art (`WWW.YTS.TO.jpg`, `*.gif`), `screens/`, `Other/`. The stated intent
was "one file per folder" — decide whether to also strip images/screens.

### 5. `sample` detection is exact-named only
`SKIP_NAMES` matches only `sample` (and rarbg/trailer/www/etrg). Variants like
`smpl-…` and `sample/` subfolder contents slip through and get scanned as films
(e.g. `smpl-720p-race2-bluray-x264-ac3.mkv` → title `smpl`).

### 6. Video extension coverage
Added `.divx`; other plausible ones still missing: `.vob`, `.iso`, `.rmvb`,
`.3gp`, `.m2ts`.
