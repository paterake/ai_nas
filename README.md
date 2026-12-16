# ai_nas

NAS-related work (Synology DS920+).

- [setup.md](setup.md) — DS412+ replacement, disk migration, DSM install, media serving, VPN, and the open Volume 1 file-system issue.

## Clone

```
git clone https://github.com/paterake/ai_nas
```

Script: `nas_media_cleanup.py` (`uv run nas_media_cleanup.py <subcommand>`; pipeline `scan → enrich → franchise → report → tidy → move → dedupe → rename → purge`; open work is in `todo/backlog.md`). Global options: `--workdir` (where `library.json`, caches and CSV outputs live) and `--purge-list` (see below). Every step reads and writes one local record per film, `library.json` in the workdir (default `~/Documents/__ai/ai_nas/`), keyed on the IMDb id; `migrate` builds it once from the older `films_enriched.csv`, `overrides.csv` and the lookup caches. `enrich` looks up only films with no match yet (`--refresh` redoes all). Hand-set fields live under a film's `manual` key in `library.json` (`genre`, `series`, `decision`) and are never overwritten.

Commands (`--help` on each lists its options):

- `migrate` one-off build of `library.json` from the older CSVs and caches (`--force` rebuilds).
- `scan` lists film folders under `--source` (or mounts the share with `--mount --host --share [--subpath]`); new folders get a record, existing films keep theirs.
- `enrich` looks up identity, ratings and genre on OMDb, then TMDB/TVDB when keys are set; `--refresh` redoes every film.
- `franchise` tags films with their Wikidata series and superhero flag.
- `report` writes `purge.md`, `low_rated.csv` and `low_rated_collections.csv`; `--list-unmatched` also prints films OMDb did not find.
- `tidy --source` strips everything but video and subtitle files from film folders; dry run unless `--apply`.
- `move --dest` moves films into genre folders; dry run unless `--apply`.
- `dedupe --source` finds a film (one IMDb id) held in two or more folders or loose files and deletes all but one: the highest resolution (read from the names), then the larger size, then the first path; dry run unless `--apply`. A film is only listed, never deleted, when its copies may not be one film or one release (a folder title that does not fit the record, unless the copy's `overrides.csv` row sets title, year or imdb_id; years more than 1 apart, part N/disc/CD/episode names, no readable resolution, TV, a copy outside `--source`, another video in a copy folder). Each deletion goes to `purged.csv`, its line leaves `purge.md`, and an `overrides.csv` row follows to the kept copy; the plan is written to `dedupe_report.csv`.
- `rename --source` renames each film's release folder to `Title (Year)`, built from its matched title and year in `library.json`; dry run unless `--apply`. Loose files, folders of several films, episodes, unmatched or doubtful matches, a matched title that has a word the folder title lacks, ignoring punctuation, apostrophes, the/a/an/and/of/part on the matched side, and roman numerals ii-x = digits 2-10 (`skip-doubtful-title`), and name collisions are skipped and listed (also in `rename_report.csv`). A folder whose `overrides.csv` row sets title, year or imdb_id is trusted (both doubt checks are skipped); a part number in the folder name (Part 1, Pt.2) of a trusted folder, or of one whose title fits the match, gives `Title (Year) - Part N` (not when the matched title already names that part). Every rename is appended to `renames.csv` and followed in `library.json`, the workdir CSVs, `purge.md` (ticks kept) and `overrides.csv`. `rename --undo renames.csv` reverses a log, newest first; dry run unless `--apply`.
- `summary` counts films per genre.
- `purge --source` deletes the films in `purge.md`; dry run unless `--apply`. Only the operator runs `purge --apply`.

`purge.md` is the purge list `report` writes: every low-rated candidate is a checkbox line. Tick `- [x]` to keep a film; the tick is remembered in `library.json` and the film moves to the Kept section on the next `report`. To purge a film the rating rule did not pick, add its name or path as an unticked line under the "Add to purge" section; `report` matches it to a film and records the decision. Ticks are carried forward by `report`; unticking a film under Kept makes it a candidate again. `purge` deletes only the unticked films. `--purge-list <file>` points `report`, `purge`, `move`, `dedupe` and `rename` at another list (`move`, `dedupe` and `rename` rewrite it).

Overrides: put `overrides.csv` (columns `name,title,year,imdb_id`, plus an optional `franchise`) in the workdir to correct a film that `enrich` gets wrong, or to put a film in a series Wikidata misses. `name` is the release folder or file name; an `imdb_id` is looked up on OMDb directly, otherwise the corrected title and year are searched. Episodes (`SxxEyy`, season folders) get status `tv` and are left alone by `move`, `purge` and `tidy`.

`todo/backlog.md` holds the open work and the record of each run.
