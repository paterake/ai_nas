# NAS media cleanup — backlog

Open work for the `video` share. Earlier runs, closed issues and superseded
designs are in git history (this file before the slim-down run, 2026-12-16).

## Run 2026-12-16: one file per film (director run)

Operator words, relay session "Film folder renaming to Title (Year)", 2026-12-16, verbatim, in order:
"this is complete overengineering / why so many link/reference files to the actual files themselves / you have completely blown this work out of all proportion"
"we just need one file / movie, location on nas, rating. / the location defines the genre / what else needs to be retained?"
The relay answered: keep five columns, movie (Title (Year), same as the folder name), location (path on the NAS; the genre folder gives the genre), rating (IMDb), imdb_id (so nothing is ever re-guessed from a name), keep (the operator keep decisions; blank means purgeable if low rated); drop genre, series and year columns (the folder says them), overrides.csv (imdb_id replaces it), the move/rename/delete logs, lookup caches, the CSV copies, backups and reports; purge.md could also go, a purge being rating below X and keep blank, read from this one file; the script cut down to read and write this one file and drop the extra steps.
Then, 22:03 GMT: "yes launch the director run".

Goal: the whole data side is one file in the workdir, `films.csv`, columns
`movie,location,rating,imdb_id,keep`, location relative to the share root.
The script keeps only the commands that keep that file current and act on it.
Carried over exactly: every film on the share with its imdb_id and rating, the
15 keep decisions, and the 60-film purge set.

Approvals: director-run standing approval (working-method rule). Charter, verbatim from the launch brief:
(a) delete classes beyond the standing ones: none. The old workdir files (library.json, overrides.csv, the CSVs, logs, caches, backups, .stale and .bak files, ai_nas_backup_2026-12-16) are NOT deleted: move them into one archive folder ~/Documents/__ai/ai_nas_archive_2026-12-16/ so the workdir holds only the one file; repo files removed through git are restorable (standing). needs autoMode.allow entry: no. (b) delegated: the file name and format, which commands survive, the keep column values, the script and README cut, limit: one data file in the workdir, every film on the share present with imdb_id and rating, the same 60-film purge dry run, the 15 keeps kept; needs autoMode.allow entry: no. (c) kept first-hand: any change on the share (no moves, renames or deletes in this run), purge --apply (never run it), deleting the archive folder, Plex, backup and DSM user, any change to agent controls (.claude, CLAUDE.md, hooks, settings).

Decisions taken under Charter (b):
- `films.csv`, one row per film folder (the folder holding the video). A film
  with copies in two folders has two rows with the same imdb_id.
- `keep` is `keep`, `purge` or blank. The 60-film purge set is a rating and
  collection rule no single rating cut reproduces, so those 60 carry `purge`.
  `purge` acts only on `purge` rows.
- Done: the old workdir files and `ai_nas_backup_2026-12-16` are in
  `~/Documents/__ai/ai_nas_archive_2026-12-16/` (`workdir/` and the backup).

Result (landed 2668623): the script is cut from 2760 to 561 lines, with `scan`,
`lookup` and `purge` only; `purge.md` is gone; README is 27 lines. `films.csv`
has 1008 rows, one per film folder on the share (a fresh share listing): built
from the archived `library.json`, then `scan` dropped 9 folders no longer on
the share (Assassins Creed, Willow, Drama/sample, Lucy, Nope, Project Power,
Real Steel, both San Andreas copies) and re-pathed 1 (Dune Part 3). Checked by
the director: purge dry run lists 60 folders, the same 60 as the old
`purge.md`; the 15 keeps are the same; no row with a home path. 9 rows had no
rating (wrong OMDb matches, blank in `library.json` too); the director set the
right `imdb_id` and rating for 8 (checked on OMDb by id, title and year): The
Revenant, Talk to Me, Emma., Hansel & Gretel - Witch Hunters, The Witch, The
Assistant, Mr. Jones, Justice League vs. The Fatal Five. A copy of the file
before that fix is in the archive folder (`films.csv.before-id-fix`).

- **Director handoff**: run ended (see Result). Was: active director `nas-slim-dir0` (generation 0). Relay:
  session "Film folder renaming to Title (Year)", `uds:/tmp/cc-socks/96890.sock`
  (pid 96890). Delegation: the operator's words quoted verbatim above (relay
  session, 2026-12-16), approval "yes launch the director run" at 22:03 GMT.
  Charter: as quoted verbatim in this section; the successor's brief repeats
  it. Landed: this intake. Next: one Sonnet worker slice (script and
  README cut, `purge.md` removed, `films.csv` built from the archived
  `library.json` and `purge.md`), landed by exact-SHA fast-forward, then the
  director checks on the product: one row per film folder on the share, purge
  dry run lists the same 60, the 15 keeps present. Worker method: `claude --bg`
  Sonnet in its own worktree (EnterWorktree with a name first), change-loop tier
  code, reviewer PASS on the staged tree, commit with no -a and no paths.
  Gotchas: OMDb key only via `zsh -ic`, never printed; share read-only, a full
  listing takes about 2.5 minutes; repo is public (no user names or home paths).
  Failed approaches: none yet. Depends on: `nas_media_cleanup.py`, `README.md`,
  `~/Documents/__ai/ai_nas_archive_2026-12-16/workdir/library.json` and
  `purge.md` in git at acb92ec. Authority order: the operator's words above,
  then the Charter, then these next steps. Leftover: worktree `nas-ren-s2`
  holds staged, uncommitted edits (a revision already landed as 723a851); left
  in place, not forced. Operator interventions this run: 0.

## Open

- **Back up before any `purge --apply`.** `setup.md` lists the Volume 1 ext4
  corruption as open, with "back up the data" as step 1. Also open: purge to a
  holding folder instead of deleting, or confirm the share's `#recycle` bin is on.
- **No rating:** `Animation/Skull (2022)` is matched to an unrated OMDb entry
  (tt28448772) and no clear right match was found. Set its `imdb_id` and
  rating in `films.csv` by hand.
- **Doubtful matches.** The Flash and Freedom Fighters The Ray matched TV
  series. Fix by setting the right `imdb_id` in `films.csv`. `lookup` fills
  only rows with no `imdb_id` or no rating, so clear the rating too when
  changing an id.
- **Duplicates on the share**: John Wick 3, The Running Man, Thunderbolts v1/v2
  (two folders each), and two copies of Harry Potter and the Sorcerer's Stone
  in one folder. The operator decides which copy goes.
- **Years** come from OMDb, which sometimes gives a later year than IMDb
  (300, 127 Hours, Gandhi, 12 Monkeys).
- **Plex as the data source?** Plex already holds IMDb ids and ratings with no
  daily quota (operator decision).
- **DSM account**: use a non-admin DSM user with read/write on `video` only;
  record the Plex library settings in `setup.md` (operator steps).

## Operator interventions by run

- 2026-12-16 nas-dir1 interventions=3
- 2026-12-16 nas-ren-dir0 interventions=5
- 2026-12-16 nas-fix-dir0 interventions=1
- 2026-12-16 nas-slim-dir0 interventions=0

