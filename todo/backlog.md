# NAS media cleanup — backlog

Continuity notes for the `video` share cleanup. Script: `nas_media_cleanup.py`
(`uv run nas_media_cleanup.py <subcommand>`; pipeline `scan → enrich → report →
tidy → move → purge`). Runtime data lives in the dataplane at
`~/Documents/__ai/ai_nas/`.

## Current state

- 1028 film folders tidied (release junk stripped; film + subtitles kept).
- 212 low-rated films purged (~398 GB).
- 1032 items moved into `~/mnt/video/Genres/` (17 genre folders):
  - 596 into real genres, **452 into `_Unknown`** (the deferred + not_found).
- Old category folders (`80s`, `action`, `PG`, `scifi`, …) are otherwise empty.

## Blocked: OMDb daily quota

The free tier is 1,000 lookups/day and resets at 00:00 UTC (≈ 08:00 Shanghai).
`enrich` returns "Request limit reached!" until then; quota errors are correctly
NOT cached, so failed titles retry on a later run.

## Next round (run after the quota resets)

1. Leftovers: `enrich` → `report` → `purge` any new low-rated → `move` the 5
   films below into `Genres/`.
2. `_Unknown` re-home: `scan --source ~/mnt/video/Genres/_Unknown` → `enrich`
   (cache reuse + the 250 deferred) → `report` → `purge` → `move --source
   ~/mnt/video/Genres --dest ~/mnt/video/Genres`.
   - Gotcha: `move --source` must be `Genres` (not `_Unknown`), otherwise the
     unit logic treats a film folder as a loose file.
3. Re-run `tidy` and handle the orphan subtitles below.

## Open issues

### 1. Five films left unsorted
Still in the old category folders (titles that start with a year, a name that is
only release tags, or a non-recognised extension). All five now scan correctly
after the `parse_name` fix; they just need `enrich` + `move`.
- `biography/1917 (2019) [1080p] [WEBRip] [5.1] [YTS.MX]`
- `scifi/1984 (1984) [1080p]`
- `scifi/2001 A Space Odyssey (1968)`
- `bollywood/Race 2 - Blu-Ray - 720p - x264 - AC3 [DDR]` (folder also holds a
  `sample/` subfolder that was scanned as a separate film)
- `horror/World War Z.divx`

### 2. Four orphan subtitles
Their companion `.mp4` was a loose file and moved on its own, leaving the `.srt`
behind. Decide: move alongside the film, or delete.
- `action/John.Wick.3.2019.HDRip.x264-MkvCage.Com.d3e8c43.eng.srt`
- `PG/Indiana.Jones.And.The.Raiders.Of.The.Lost.Ark.1981.1080p.BluRay.x264.YIFY.srt`
- `PG/Indiana.Jones.And.The.Temple.Of.Doom.1984.1080p.BluRay.x264.YIFY.srt`
- `PG/The.Amazing.Spiderman.2012.1080p.BrRip.x264.YIFY.srt`

### 3. `_Unknown` films need re-homing
452 films not yet in a genre folder (250 deferred + 197 not_found + a few with no
genre). Resolve after the top-up.

### 4. Wrong OMDb matches
OMDb title search sometimes returns the wrong entry, leaving a blank IMDb/RT and
a wrong genre:
- `Gosford Park (2001)` matched `The Authenticity of Gosford Park`
- `John Wick 3` matched series `John Wick 3: Truth Serum`
- `The Amazing Spiderman` matched `The Amazing Spiderman 2 Webb Cut`
Consider preferring the exact-title/movie-type hit and skipping short/series hits.

### 5. 197 titles not found on OMDb
Mostly parses like `Indiana Jones And The Raiders Of The Lost Ark` and
`Harry Potter and the Sorcerers Stone`. Could improve with a colon/article-
normalised retry or a manual override list.

### 6. `tidy` keeps non-video side files
`tidy` strips `.nfo/.txt/.exe` and promo videos but keeps images and folders:
cover art (`WWW.YTS.TO.jpg`, `*.gif`), `screens/`, `Other/`. The stated intent
was "one file per folder" — decide whether to also strip images/screens.

### 7. `sample` detection is exact-named only
`SKIP_NAMES` matches only `sample` (and rarbg/trailer/www/etrg). Variants like
`smpl-…` and `sample/` subfolder contents slip through and get scanned as films
(e.g. `smpl-720p-race2-bluray-x264-ac3.mkv` → title `smpl`).

### 8. Video extension coverage
Added `.divx`; other plausible ones still missing: `.vob`, `.iso`, `.rmvb`,
`.3gp`, `.m2ts`.

### 9. Unpushed commit
`cf588b1` (parse fix + `.divx`) is local; `main` is ahead of `origin/main` by 1.
