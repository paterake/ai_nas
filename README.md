# ai_nas

NAS-related work (Synology DS920+): [setup.md](setup.md) for the box.

Open: back up the `video` share, or turn on its recycle bin, before any `purge --apply` (`setup.md` also lists the Volume 1 file-system warning, whose fix starts with a backup).

```
git clone https://github.com/paterake/ai_nas
```

`nas_media_cleanup.py` keeps one file, `films.csv`, in the workdir (`--workdir`, default `~/Documents/__ai/ai_nas/`). One row per film folder on the share, with these columns:

- `movie`: `Title (Year)`.
- `location`: the folder that holds the video, relative to the share root. Its top folder is the genre.
- `rating`: the IMDb rating.
- `imdb_id`: the IMDb match. To correct a wrong match, edit it and run `lookup` again.
- `keep`: `keep`, `purge` or blank. Edit this cell to mark a film.

Three commands (the share root defaults to `~/mnt/video`, option `--root`):

- `scan` lists the share (read-only), adds a row for each new film folder, re-paths a row whose folder moved to another genre, drops rows whose folder is gone, and prints what changed.
- `lookup` fills `movie`, `imdb_id` and `rating` from OMDb (`$OMDB_API_KEY`) for rows that lack them.
- `purge` lists the rows with `keep` = `purge` (a dry run). `--apply` deletes those folders and their rows. Only the operator runs `purge --apply`.

```
uv run nas_media_cleanup.py scan
uv run nas_media_cleanup.py lookup
uv run nas_media_cleanup.py purge
```

## Operator interventions by run

- 2026-12-16 nas-dir1 interventions=3
- 2026-12-16 nas-ren-dir0 interventions=5
- 2026-12-16 nas-fix-dir0 interventions=1
- 2026-12-16 nas-slim-dir0 interventions=0
