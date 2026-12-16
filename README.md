# ai_nas

NAS-related work (Synology DS920+).

- [setup.md](setup.md) — DS412+ replacement, disk migration, DSM install, media serving, VPN, and the open Volume 1 file-system issue.

## Clone

```
git clone https://github.com/paterake/ai_nas
```

Script: `nas_media_cleanup.py` (`uv run nas_media_cleanup.py <subcommand>`; pipeline `scan → enrich → franchise → report → tidy → move → purge`, see `todo/backlog.md`). Every step reads and writes one local record per film, `library.json` in the workdir (default `~/Documents/__ai/ai_nas/`), keyed on the IMDb id; `migrate` builds it once from the older `films_enriched.csv`, `overrides.csv` and the lookup caches. `enrich` looks up only films with no match yet (`--refresh` redoes all). Hand-set fields live under a film's `manual` key in `library.json` (`genre`, `series`, `decision`) and are never overwritten.

`purge.md` is the purge list `report` writes: every low-rated candidate is a checkbox line. Tick `- [x]` to keep a film; the tick is remembered in `library.json` and the film moves to the Kept section on the next `report`. To purge a film the rating rule did not pick, add its name or path under "Add to purge". `purge` deletes only the unticked films (dry run unless `--apply`). `--purge-list <file>` points `report` and `purge` at another list.

Overrides: put `overrides.csv` (columns `name,title,year,imdb_id`, plus an optional `franchise`) in the workdir to correct a film that `enrich` gets wrong, or to put a film in a series Wikidata misses. `name` is the release folder or file name; an `imdb_id` is looked up on OMDb directly, otherwise the corrected title and year are searched. Episodes (`SxxEyy`, season folders) get status `tv` and are left alone by `move`, `purge` and `tidy`.
