# NAS media cleanup — backlog

Continuity notes for the `video` share cleanup. Script: `nas_media_cleanup.py`
(`uv run nas_media_cleanup.py <subcommand>`; pipeline `scan → enrich → franchise
→ report → tidy → move → purge`). Runtime data lives in the dataplane at
`~/Documents/__ai/ai_nas/`.

## Current state (2026-12-15, after the re-org)

- Film folders hold only video and subtitle files (issue 10; `tidy` dry run plans 0).
- 212 low-rated films purged (~398 GB) in an earlier round.
- **1024 films, all matched** with OMDb genres and ratings (TVDB-only rows were
  re-looked-up on OMDb by IMDb id; messy names fixed via 45 rows in
  `~/Documents/__ai/ai_nas/overrides.csv`). `films.csv` comes from `scan`.
- Re-org applied: each film sits in its **most specific genre** (`GENRE_RANK`,
  Action ranked broadest), each series in one `<Genre>/<Series>/` folder
  (`SERIES_ALIAS` names, `SERIES_GENRE` pins, e.g. `Sci-Fi/Star Wars` with all
  12 incl. Rogue One, Solo, The Clone Wars), superhero films in `Superhero/`.
  `_Unknown` is empty; a fresh `move` dry run plans 0 moves.
- Ready Or Not Here I Come (2026) was mismatched to a 1985 Reality-TV title;
  an override (tt33978029, "Ready or Not 2: Here I Come") moved it to
  `Horror/`, and the emptied `Reality-TV/` folder was removed.
- Split (2016 folder) was matched to a 2016 romance (IMDb 2.9, `Sport/`); an
  override (tt4972582, Shyamalan's Split) moved it to `Horror/`. Halloween
  (4 films) and Riddick (2) had no Wikidata series; overrides set the
  franchise, so they sit in `Horror/Halloween/` and `Sci-Fi/Riddick/` and are
  spared by the purge.
- The Mandalorian was deleted at the operator's request (no other TV on the share).
- Alien and Predator stay separate series folders (operator decision).

## Library layout (decided)

- Genre is the top folder: `~/mnt/video/<Genre>/<release folder>/`.
- A film in a Wikidata series nests under one genre folder for the whole
  series, when ≥2 of that series are present: the series genre is its members'
  most common genre (a tie goes to the more specific one; `SERIES_GENRE` pins
  odd ones), e.g. `Fantasy/Harry Potter/…`, `Sci-Fi/Star Wars/…`,
  `Thriller/Bourne/…`.
- Every other film goes to its most specific genre (`GENRE_RANK`, Action
  broadest).
- Superhero films (MCU, DC, Sony's Spider-Man Universe) go to a single
  **top-level** `Superhero/` folder — the one exception to genre nesting
  (keyed on the Wikidata "superhero film" genre, on the film OR its series).
- The rating purge **spares every collection/franchise member**, even a lone
  one — deliberate sets are never split.
- A film is low-rated at IMDb <= 5 or Rotten Tomatoes < 60%, but **IMDb >= 7
  always keeps it** (`IMDB_KEEP`; operator, 2026-12-15: "keep imdb 7+").
- Franchise data: Wikidata SPARQL `P179` (part of the series), keyed on the
  IMDb id, no API key (the `franchise` subcommand; cache
  `wikidata_franchise_cache.json`). TMDB is not used — its signup was refused.

## Blocked

- OMDb free tier is 1,000/day, resets 00:00 UTC (≈08:00 Shanghai); quota errors
  are NOT cached, so deferred titles retry on a later run.

## Next round

1. For new or changed films: `scan --source ~/mnt/video` → `enrich` →
   `franchise` → `move --source ~/mnt/video --dest ~/mnt/video` (dry run, then
   `--apply`). Always `scan` first: `enrich` rebuilds rows from `films.csv`, so
   stale paths there make `move` skip films. Look-ups are cached, so a re-run
   queries only new films.
2. Purge round (not run since the re-org): `report` writes `purge.md` in this
   repo (operator, 2026-12-15: "make it a simple easy to read .md file i can
   edit"); delete a line to keep that film. Then `purge --source ~/mnt/video`
   (dry run, then `--apply`) deletes only the films still listed. `move` keeps
   its paths current; a path no longer on disk stops the purge.
3. A film placed wrongly: add a row to `overrides.csv` (title/year, imdb_id, or
   franchise), then re-run steps from `enrich`.

## Open issues

### 1. `_Unknown` films need re-homing (resolved)
All re-homed by the re-org; `_Unknown` is empty. Spider-Man titles are in
`Superhero/` (see issue 9).

### 2. Wrong OMDb matches (resolved)
OMDb's title search was taking the *first* hit, so a same-named series,
making-of or fan cut won over the film:
- `Gosford Park (2001)` matched `The Authenticity of Gosford Park`
- `John Wick 3` matched series `John Wick 3: Truth Serum`
- `The Amazing Spiderman` matched `The Amazing Spiderman 2 Webb Cut`
`omdb_lookup` now ranks the hits (a film beats a series/game; an exact title
beats a prefix; the year then has to line up). Resolved 2026-12-15: the old
bad matches were still cached, so each of the three has its own row in
`overrides.csv`: John Wick 3 (corrected title, now Parabellum), The Amazing
Spiderman 2012 (corrected title) and Gosford Park (IMDb id tt0280707, moved from
Documentary to Mystery).

### 9. Stray duplicate of The Amazing Spider-Man (2012) (resolved)
`Sci-Fi/The.Amazing.Spiderman.2012.1080p.BrRip.x264.YIFY.mp4` was a *separate*
encode of the film already held in
`Superhero/The Amazing Spiderman (2012) [1080p]/` (same byte size, but `cmp`
differed at char 85520385 on both reads — not byte-identical). Deleted the
loose copy; the folder copy (with its `.srt` + cover) is kept.

### 10. Strip everything but video + subtitles (resolved, 2026-12-15)
Operator: "drop all the none essential files, like the txt, and jpg files,
leaving the mp4/movie files and the subtitle files". `junk_in` in
`nas_media_cleanup.py` keeps only video files (not samples), subtitle
files/folders and sub-folders that still hold a video or subtitle. A subtitle
is known by extension or, failing that, by SRT cue timing in its first 1 KB:
`Crime/Casino (1995)/Casino 1995.720p.BrRip.x264.YIFY` is an SRT with no
`.srt`. Inspected first dry run: the 33 extension-less files were 32
`.DS_Store` and one saved HTML page (Train to Busan, a failed subtitle
download); the 34 `Other/`/`Poster/` dirs held only `.txt` and one `.jpg`.
`tidy --source ~/mnt/video` dry run: 614 items from 1021 folders, 0 video or
subtitle files. Applied: 614 removed, exactly the reviewed plan; a fresh dry run
plans 0. Film folders now hold only video and subtitle files. Supersedes issue 4.

### 3. Titles not found on OMDb (resolved)
All matched; messy names are fixed per film with a row in `overrides.csv` (see
Next round 3). A colon/article-normalised retry is still possible if new films
miss.

### 4. `tidy` keeps non-video side files (resolved by issue 10)
Decided: strip images and non-media folders too; `tidy` now keeps only video
and subtitles (issue 10).

### 5. `sample` detection is exact-named only
`SKIP_NAMES` matches only `sample` (and rarbg/trailer/www/etrg). Variants like
`smpl-…` and `sample/` subfolder contents slip through and get scanned as films
(e.g. `smpl-720p-race2-bluray-x264-ac3.mkv` → title `smpl`).

### 6. Video extension coverage (resolved)
`.divx` was added earlier. Added `.vob`, `.iso`, `.rmvb`, `.mk3d`, `.3gp`,
`.m2ts` (operator, 2026-12-15); `.mkv` was already in. `tidy` deletes any file
whose extension is not in `VIDEO_EXTS` or a subtitle, so add new formats here
first. Disc rips: a DVD's `VIDEO_TS/` holds several `.vob` files and a
Blu-ray's `BDMV/STREAM/` several `.m2ts` files, which `scan` lists as separate
films. `tidy` cleans each film's unit folder (`unit_of`). Generic names such as
`VTS_01_1` usually get different lookups, so each file is its own unit and
`tidy` leaves the rip alone. But when the folder holding the `.vob` files
(`VIDEO_TS/`, or the film folder for loose files) is the unit, because it has
one video row or all its rows share one IMDb id, `tidy` deletes the non-video
files beside them (`.ifo`/`.bup`, or `.bdmv`/`.clpi`/`.mpls` when loose), and
the rip no longer plays as a disc. `BDMV/STREAM/` as a unit loses nothing: the
Blu-ray metadata is in sibling folders.

### 7. Stale SMB mount not detected
`mount_smb` returns early when `os.path.ismount(mountpoint)` is true, but a
dropped SMB socket still reports mounted — so `--mount` won't remount a dead
share (the scan then hangs with `Socket is not connected`). Test the path and
remount when it is unreachable.

### 8. `scan` is slow over SMB
`cmd_scan` walks with `rglob("*")` + `is_file()`, one stat per file; over a
latent link this takes ~15–20 min for ~1000 files. Use a directory listing that
carries entry types (an `os.walk`/scandir walk, or a NAS-side `find`) instead.
