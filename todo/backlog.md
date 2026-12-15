# NAS media cleanup — backlog

Continuity notes for the `video` share cleanup. Script: `nas_media_cleanup.py`
(`uv run nas_media_cleanup.py <subcommand>`; pipeline `scan → enrich → franchise
→ report → tidy → move → purge`). Runtime data lives in the dataplane at
`~/Documents/__ai/ai_nas/`.

## Current state

- Film folders tidied: release junk stripped, film + subtitles kept.
- 212 low-rated films purged (~398 GB) in an earlier round.
- The library sits directly at the share root, `~/mnt/video/<Genre>/`.
- `films.csv` regenerated for the current layout: **1050 films / 1339 dirs**
  (452 in `_Unknown`), via a one-off `os.walk` lister rather than `scan` (see
  issue 8).
- `films_enriched.csv`: **980/1050 matched** (604 OMDb + 376 TVDB); 25
  not_found, 45 deferred (OMDb quota spent). TVDB now fills OMDb's gaps.

## Library layout (decided)

- Genre is the top folder: `~/mnt/video/<Genre>/<release folder>/`.
- A film in a TMDB collection/franchise nests under its genre, when ≥2 of that
  franchise are present: `Fantasy/Harry Potter/…`, `Action/James Bond/…`,
  `Sci-Fi/The Maze Runner/…`.
- Superhero films (MCU, DC, Sony's Spider-Man Universe) go to a single
  **top-level** `Superhero/` folder — the one exception to genre nesting
  (keyed on the Wikidata "superhero film" genre, on the film OR its series).
- The rating purge **spares every collection/franchise member**, even a lone
  one — deliberate sets are never split.
- Franchise data: Wikidata SPARQL `P179` (part of the series), keyed on the
  IMDb id, no API key (the `franchise` subcommand; cache
  `wikidata_franchise_cache.json`). TMDB is not used — its signup was refused.

## Blocked

- OMDb free tier is 1,000/day, resets 00:00 UTC (≈08:00 Shanghai); quota errors
  are NOT cached, so deferred titles retry on a later run.

## Next round

1. After the OMDb quota resets, run the pipeline in order:
   `scan` (refresh paths for the re-orged tree) → `enrich` (top-up the deferred)
   → `franchise` → `report` →
   `move --source ~/mnt/video --dest ~/mnt/video` (dry-run, then `--apply`) →
   `purge --source ~/mnt/video` (dry-run, then `--apply`) → `tidy`.
   - The Wikidata cache was dropped after the superhero-query change, so
     `franchise` re-queries every id (cheap, ~10 requests).
   - Gotcha: `move`/`purge` `--source` must be the share root (`~/mnt/video`),
     not `_Unknown`, or the unit logic treats a film folder as a loose file.
2. Review `low_rated.csv` before purging; `low_rated_collections.csv` is the
   spared set (all collection/franchise members).

## Open issues

### 1. `_Unknown` films need re-homing
Not yet in a genre folder. Resolve after the enrich top-up + `franchise` run.
Spider-Man titles were moved into `Superhero/` by hand (see issue 9 for the
one leftover duplicate).

### 2. Wrong OMDb matches (search fallback fixed)
OMDb's title search was taking the *first* hit, so a same-named series,
making-of or fan cut won over the film:
- `Gosford Park (2001)` matched `The Authenticity of Gosford Park`
- `John Wick 3` matched series `John Wick 3: Truth Serum`
- `The Amazing Spiderman` matched `The Amazing Spiderman 2 Webb Cut`
`omdb_lookup` now ranks the hits (a film beats a series/game; an exact title
beats a prefix; the year then has to line up). Confirm on the next
quota-available `enrich` run.

### 9. Stray duplicate of The Amazing Spider-Man (2012) (resolved)
`Sci-Fi/The.Amazing.Spiderman.2012.1080p.BrRip.x264.YIFY.mp4` was a *separate*
encode of the film already held in
`Superhero/The Amazing Spiderman (2012) [1080p]/` (same byte size, but `cmp`
differed at char 85520385 on both reads — not byte-identical). Deleted the
loose copy; the folder copy (with its `.srt` + cover) is kept.

### 3. Titles not found on OMDb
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

### 7. Stale SMB mount not detected
`mount_smb` returns early when `os.path.ismount(mountpoint)` is true, but a
dropped SMB socket still reports mounted — so `--mount` won't remount a dead
share (the scan then hangs with `Socket is not connected`). Test the path and
remount when it is unreachable.

### 8. `scan` is slow over SMB
`cmd_scan` walks with `rglob("*")` + `is_file()`, one stat per file; over a
latent link this takes ~15–20 min for ~1000 files. Use a directory listing that
carries entry types (an `os.walk`/scandir walk, or a NAS-side `find`) instead.
