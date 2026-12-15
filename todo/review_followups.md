# NAS media cleanup — review follow-ups

Findings from a review of `nas_media_cleanup.py` and the dataplane data
(`~/Documents/__ai/ai_nas/`) on 2026-12-15, taken while Trae was still working
through `todo/backlog.md`. Pick these up only after Trae's current task is done:
re-read `backlog.md` and the script first, because some of this may have moved
on. The numbers below come from `films_enriched.csv` as it stood on 2026-12-15.

Items marked [x] were built on 2026-12-15 (dry-run checked, not yet applied); the rest are open.

## Decisions for the operator (before any code)

- [x] **How a film's genre is chosen: DECIDED, take the most specific genre.** Built 2026-12-15: `GENRE_RANK` and `pick_genre`; `move` recomputes from the stored `genres` column. Dry-run checked, not yet applied.
  Operator, 2026-12-15: "when films belong to multipl genres. Take the least
  generic/broad one. For example a lot of scifi/super hero films will fall into
  : action, scifi / action, superhero / action, horror etc etc … I think the
  current approach will put them into action for example when it should go into
  the more specialised/specific genre". Not covered by Trae's current work: the
  script still sets `main_genre = genres[0]` in `make_record`.
  To build: a ranked list from most specific to broadest, e.g. Superhero >
  Sci-Fi > Horror > Fantasy > Western > War > Musical > Animation > Documentary
  > Sport > Biography > History > Mystery > Romance > Crime > Thriller > Family >
  Comedy > Adventure > Drama > Action (agree the exact order with the operator).
  `main_genre` becomes the highest-ranked genre the film has, whatever the
  source's order. Choose it in one place, after the genres are mapped onto the
  IMDb names, so OMDb and TVDB rows follow the same rule. Then re-plan `move`
  (most films now in `Action/` will move). Background: right now `main_genre` = the first genre
  the source lists. OMDb lists IMDb genres alphabetically (446/557 multi-genre
  OMDb rows are in alphabetical order), so the folders are sorted alphabetically,
  not by what the film is: Action 336, Sci-Fi 10, Fantasy 17. Harry Potter
  (`Adventure, Family, Fantasy`) goes to `Adventure/`, not the `Fantasy/` that
  `backlog.md` expects. Maze Runner goes to `Action/`, not `Sci-Fi/`. TVDB rows
  (376) use TVDB's own genre order, so the rule isn't consistent either.
- [x] **One genre per series.** 11 series currently have members in different
  genres (Star Wars, Alien, Home Alone, Twilight, Now You See Me, NeverEnding
  Story, Jeepers Creepers, …), so they'd split into `Action/Star Wars` and
  `Adventure/Star Wars`. Option: give the whole series its most common genre
  (or its highest-priority one). Built 2026-12-15: a series of 2+ films takes its members' most common genre, ties to the more specific one; dry-run checked, not yet applied.
- [ ] **Plex as the data source?** Plex has already matched every film
  (IMDb/TMDB ids, ratings, genres, collections) with no daily quota. Reading that
  from the Plex API (`/library/sections/<id>/all?includeGuids=1`) could replace
  OMDb and TVDB, the bottleneck and the main source of wrong matches. Wikidata
  stays for the superhero flag. Genre folders are still worth having for the
  Samsung TV's DLNA browsing.
- [ ] **Work from the release folders, not the video files** (operator,
  2026-12-15: "the folder names generally are sufficient without needing to
  drill into the folder itself onto the mp4/video file"). Have `scan` list the
  film folders (`<Genre>/<folder>`, `<Genre>/<Series>/<folder>`,
  `Superhero/<folder>`) and parse the title and year from the folder name. Use
  the file name only for a video loose in a genre or series folder. Benefits:
  - `scan` is much faster over SMB: one listing per genre folder instead of a
    stat on every file (backlog issue 8).
  - The folder is the unit everywhere, which fixes the folder-depth bug below.
  - Samples, extras and subtitle folders never get counted as films (backlog
    issue 5).

  Still to handle:
  - A folder that holds several films (box set) or a TV season: flag it for
    review rather than guessing.
  - A folder name with no title in it, only tags: fall back to the video's
    file name.
  - Telling a series folder from a release folder inside a genre: a series
    folder holds subfolders, a release folder holds a video.
- [ ] **Rename folders to `Title (Year)`?** That improves Plex matching and
  makes the folders readable.
- [ ] **Purge to a holding folder, not a permanent delete?** (or confirm the
  share's #recycle bin is on).
- [ ] **Back up before the next `--apply`.** `setup.md` still lists the Volume 1
  ext4 corruption as open, with "back up the data" as step 1.

## Target design: a single local record per film (DECIDED)

Operator, 2026-12-15: "this is a one off activity - we dont need to keep
querying these movie databases once we have built a local cache against the
films we have right - and also captured things like their idmb/rotten tomoatoe
or any other movie rating?" Then "yes add it to the todo".

Goal: one round to fill the gaps, then one local file is the only source for
`report`, `purge`, the genre choice and `move`. No online lookups after that,
except for a film added later or a deliberate refresh.

Where things stood on 2026-12-15 (`films_enriched.csv` and the caches):
- 980/1050 matched. 604 via OMDb: 574 have an IMDb rating, 523 an RT rating.
  376 via TVDB: no ratings at all (TVDB has none), but every one has an IMDb id.
- 45 deferred (OMDb quota), 25 not_found.
- `omdb_cache.json` holds the full OMDb answer (IMDb 772, Rotten Tomatoes 716,
  Metacritic 651 rating entries). Wikidata is queried only for the series,
  studio and superhero flag, not genres.
- The OMDb, TMDB and TVDB caches are keyed on the parsed `title|year` (the
  Wikidata cache is keyed on IMDb id), so renaming a folder or changing the
  parser misses those caches and triggers a fresh online lookup, and wrong
  matches stay cached.

Steps:
- [ ] **Fill the gaps, once.**
  - Look up the 376 TVDB-only films on OMDb by IMDb id (`i=tt…`). An id lookup
    is exact and fits in one day's quota.
  - Re-run the 45 deferred and the 25 not_found films.
  - Correct the known wrong matches.
  - Put whatever still fails in a manual list.
- [ ] **Build the local file**, keyed by IMDb id (a manual key for a film
  without one). It should be JSON or CSV in the dataplane, e.g.
  `~/Documents/__ai/ai_nas/library.json`. Per film:
  - the folder path(s);
  - the title and year;
  - IMDb rating and votes, Rotten Tomatoes, Metacritic;
  - each source's genre list, and the chosen genre (the most-specific-genre
    rule above);
  - the series and superhero flag;
  - the match source;
  - a manual override field (genre, series, keep/purge, match).
- [ ] **Have the later steps read only this file.** `report`, `purge`, the
  genre choice and `move` read it. `move --apply` (and `purge --apply`) update
  its paths, so the run-order bug below goes away. A re-scan only adds new
  folders and keeps existing films matched to their record by path.
- [ ] **Lookups only on request.** Look a film up online only when it has no
  record, or when a refresh flag is passed.

Ties in with: working from folders (decisions above); the wrong-match cache
bug; the run-order bug. The Plex option above is another way to fill the
gaps, not a replacement for the local file.

## Bugs

- [x] **A loose file in a series folder is treated as a whole film** Built 2026-12-15 in `nas_media_cleanup.py`; dry-run checked, not yet applied to the share.
  (`unit = video if video.parent.parent == root else video.parent`, in `cmd_move`,
  `cmd_purge`, `cmd_tidy`). `move` puts a loose file into `Genre/Series/file.mp4`.
  On the next run the unit becomes the whole `Genre/Series/` folder: `move` skips it
  when the target lands inside itself (guard at `unit in target.parents`), but if
  any member of that series resolves to a different genre, to `Superhero/` or to
  no franchise, `move` relocates the whole series folder (e.g.
  `Action/Indiana Jones` → `Adventure/Indiana Jones/Indiana Jones`). `purge`
  would `rmtree` the whole series folder, and `tidy` treats it as a release
  folder. The current plan does this:
  `Action/Indiana.Jones…Temple.Of.Doom…mp4` → `Action/Indiana Jones/`.
  Fix: switch to working from folders (see the decision above). Failing that,
  the unit is the video's folder only when that folder holds just this one
  video and is not a genre or series folder; otherwise it's the file.
  The same rule turns a video loose at the share root into the unit `root`,
  which would move the whole share. `purge`'s safety check catches that case;
  `move` doesn't.
- [x] **The run order in `backlog.md` makes `purge` and `tidy` do nothing after
  `move`.** `move --apply` doesn't update the paths in `films_enriched.csv` or
  `low_rated.csv`, so `purge` skips every film as missing and `tidy` finds no
  folders. Fix: run `report → purge → tidy → move`, then re-scan; or have `move`
  rewrite the paths. Built 2026-12-15: `move --apply` rewrites paths in the CSVs (whole path components); not yet run for real.
- [ ] **Bad OMDb matches stay in the cache.** The new match ranking never runs
  for titles already in `omdb_cache.json`. Still wrong in the data now:
  - `The Amazing Spiderman` → "…2 Webb Cut" (2021)
  - `The Godfather Part 2` → a 2018 TV series
  - `Planes Trains and Automobiles` → a *Con Air* making-of
  - `Mr Nice` → *No More Mr Nice Guy*

  10 matches are TV series; 12 are more than a year off from the file's year.
  Fix: drop the cache entries where the type is not `movie` or the year is off
  by more than 1, then re-run `enrich`. Also make `purge` refuse any film whose
  match is in doubt.
- [ ] **OMDb match rules are too loose.** `best_search_hit` accepts hits whose
  title doesn't match at all (title_rank 2), and falls back to a TV series when
  there's no film hit. The `t=` lookup doesn't pass `type=movie`.
- [ ] **The TVDB lookup takes `hits[0]`**, the same first-hit mistake that was
  just fixed for OMDb (376 matches came from it). A failed login (empty token →
  401) or a bad key is cached as `{}` = "not found" for good. TMDB has the same
  caching flaw, and TMDB is unused anyway (signup was refused).
- [ ] **`franchise` writes the CSV even after a Wikidata error.** Unfetched ids
  get blank `franchise`/`superhero` fields, and a later `move` pulls those films
  back out of their series folders and `Superhero/`. `enrich` also rewrites
  `films_enriched.csv` without those fields. Fix: stop on a fetch error; make
  `move` refuse a CSV that has no `franchise`/`superhero` columns.
- [ ] **`purged.csv` is overwritten on every run.** The record of the first
  round's 212 deletions is gone. Fix: append, with a timestamp.
- [x] Series size is counted per video file, so a film split into two files
  counts as two films. Built 2026-12-15 (counted by IMDb id).
- [x] `safe_name` gives "Fast  Furious" (double space) from "Fast & Furious". Built 2026-12-15 in `nas_media_cleanup.py`; dry-run checked, not yet applied to the share.
  Squash spaces, and turn `&` into `and`.
- [x] Both Mandalorian seasons (2×8 episodes, `_Unknown/The Mandalorian Season
  N…`) go through the films pipeline. Move them to a TV share or library. `enrich` now marks episodes (`SxxEyy`, season folders) status `tv`; `move`, `purge`, `tidy` skip them. Moving them to a TV share is still the operator's call.

## Housekeeping

- [ ] `films.csv` came from a one-off `os.walk` script, not `scan`, so the
  pipeline can't be re-run from scratch. Put that script's walk into `scan`
  (backlog issue 8).
- [ ] The script mounts the share with the `DS_VIDEO_ADMIN_*` account. Use a
  non-admin DSM user with read/write on `video` only.
- [ ] `README.md` should mention the script and `todo/`. `setup.md` should
  record the Plex library settings (including whether automatic collections is
  on).
- [ ] `moves.csv` (2026-12-15 00:24) is stale: 468/469 targets end in " (n)" and
  every entry is `kind=file`. Don't apply it; plan the moves again.
