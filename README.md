# ai_nas

NAS-related work (Synology DS920+): [setup.md](setup.md) for the box.

Family film taste, for choosing films to add: [film_taste.md](film_taste.md).

Open: back up the `video` share, or turn on its recycle bin, before any `purge --apply` (`setup.md` also lists the Volume 1 file-system warning, whose fix starts with a backup).

```
git clone https://github.com/paterake/ai_nas
```

`nas_media_cleanup.py` keeps one file, the workbook `films.xlsx` (first worksheet), in the workdir (`--workdir`, default `~/Documents/__ai/ai_nas/`). One row per film folder on the share, with these columns:

- `location`: the folders above the film folder, relative to the share root, e.g. `Action` or `Thriller/James Bond`. Its top folder is the genre.
- `title`: the film's folder name. The film folder is `<root>/<location>/<title>`.
- `rating`: the IMDb rating.
- `rt_rating`: the Rotten Tomatoes critics score, or `-` when OMDb has none.
- `imdb_id`: the IMDb match. To correct a wrong match, edit it and run `lookup` again.
- `keep`: `keep`, `purge` or blank. Edit this cell to mark a film.

Every write sorts the rows by location, then title (case-insensitive). An old `films.csv` (columns `movie,location,rating,imdb_id,keep`) is read once, converted, and the next write creates `films.xlsx`.

Three commands (the share root defaults to `~/mnt/video`, option `--root`):

- `scan` lists the share (read-only), adds a row for each new film folder, re-paths a row whose folder moved to another genre, drops rows whose folder is gone, and prints what changed.
- `lookup` fills `imdb_id`, `rating` and `rt_rating` from OMDb (`$OMDB_API_KEY`) for rows that lack them.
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
