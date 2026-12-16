# NAS media cleanup — backlog

Continuity notes for the `video` share cleanup. Script: `nas_media_cleanup.py`
(`uv run nas_media_cleanup.py <subcommand>`; pipeline `scan → enrich → franchise
→ report → tidy → move → purge`). Runtime data lives in the dataplane at
`~/Documents/__ai/ai_nas/`.

## Run 2026-12-16: fix the wrong matches and rename the skipped films (director run)

Operator, 2026-12-16, in the relay session "Film folder renaming to Title
(Year)", verbatim: "cant you simply review on imdb", then "yes go ahead and
build the list", then at 21:23 GMT, after the relay proposed a run to add the
reviewed rows to `overrides.csv` and look the films up again, make `rename`
trust any folder with an `overrides.csv` row, move the misfiled films back to
their right genre, rename them, and remove the 720p copy of To Live and Die
in L.A.: "yes launch the director run".

Input: the relay reviewed the 62 doubtful or unmatched skips of issue 16
against OMDb by IMDb id and wrote `overrides_proposed.csv` in the workdir: 28
rows (release folder name and the right `imdb_id`) for folders matched to the
wrong film. 31 other skips were matched correctly but skipped by the title
guard, which ignores `overrides.csv`. Left alone: The Flash and Freedom
Fighters The Ray (TV series) and `Drama/sample` (a preview clip of Race 2).

Scope: (1) append the 28 rows to `overrides.csv`, run `enrich`, check each
film carries the new IMDb id; (2) code: the rename guards (`title_doubt`, and
`match_doubt` inside `rename`) trust a folder whose `overrides.csv` row sets
the match; miniseries parts (Part1, Part2...) do not collide into one name;
(3) `move` dry run, then `--apply` for the films whose genre changed through
these fixes only; (4) `rename` dry run, then `--apply`, same safeguards as the
last run; (5) delete the 720p copy of To Live and Die in L.A. under the
operator's duplicate rule; (6) issue 16 and README updated.

Duplicate rule, operator, relay session, 2026-12-16 about 19:35 GMT,
verbatim: "if dups are found - just delete one of them - this is perfectly
fine - and where dups exist at different resoltions take the higher res and
drop the lower res.  most are 720 or 1080 anyway.  and if the dups are of the
same res - then just drop any one of them - this is approved".

Charter: (a) delete classes beyond the standing ones: the lower-resolution
copy of a duplicated film, per the operator rule above; no other deletes of
share data; needs autoMode.allow entry: yes (none was added, so it runs only
on a line the operator types in the director's session). (b) delegated:
`move --apply` and `rename --apply` on the share for the films these fixes
touch, limit: dry runs list only those films, no collisions, share lists
reliably, rename undo proven on a copy, afterwards `tidy` dry run 0, `purge`
dry run 60 (or explain any change) with the operator's 15 keep ticks kept;
design of the guard change and any confirming override rows; needs
autoMode.allow entry: no. (c) kept first-hand: any other delete (including
`Drama/sample`), `purge --apply` (never run it), Plex, backup and DSM user
(issue 13), any change to agent controls (.claude, CLAUDE.md, hooks,
settings).

Design (director, Charter b): a folder is trusted by `rename` when its
`overrides.csv` row sets the match (`title`, `year` or `imdb_id`); a row that
sets only `franchise` does not count. The 31 correctly matched skips get a
confirming row with their current `imdb_id`, so the decision is recorded in
the data rather than in a looser guard. A folder name with a part number
(`Part1`, `Part.01`, `Pt 2`) gets ` - Part N` after `Title (Year)`.

- **Run ended 2026-12-16** by `nas-fix-dir0` (generation 0, no successor).
  Operator, typed first-hand in the director's session: "run dedupe --apply
  on the share". `dedupe --apply` deleted the 720p copy of To Live and Die
  in L.A. (row in `purged.csv`); `rename --apply` named the kept 1080p copy
  `To Live and Die in L.A. (1985)` and Hansel was undone again
  (`renames_hansel_undo3.csv`). After: `move` 1 (stale Assassins Creed
  record), `tidy` 0, `purge` 60, 15 keep ticks kept, `rename` plans only
  Hansel. Teardown: the worker `nas-fix-s1` and the earlier `nas-ren-dir0`
  session removed with their worktrees. Left: the `nas-dir1-docs` and
  `nas-ren-s2` worktrees (stale locks; `nas-ren-s2` holds an uncommitted
  revision already landed as 723a851). Open items are issue 16. Operator
  interventions this run: 1 (the dedupe line, as the Charter planned).
- **Director handoff** (as last updated during the run): active director `nas-fix-dir0` (generation 0). Relay:
  session "Film folder renaming to Title (Year)", address
  `uds:/tmp/cc-socks/96890.sock` (pid 96890). Landed: this intake
  (fcf2c56); `rename` and `dedupe` trust a folder whose `overrides.csv` row
  sets the match, part suffix (8568d0a); Unicode-normalised "already
  correct" test in `rename` (ac95baf). Done on the data: 28 proposed rows
  plus 23 confirming rows added to `overrides.csv` (8 of the 31 correct
  skips already had a row; Clone Wars kept its franchise and got the id);
  `enrich` and `franchise` run, every override id matches its record. The
  old wrong match had joined Breaking Dawn Part 1 with The Twilight Saga 1
  in one record; the director split it out (own record, confirming row,
  `library.json.bak-before-twilight-split`). Done on the share: `move
  --apply` moved 24 films (the 25th, Assassins Creed, is gone from the
  share); undo proven on a local mirror (55 renames and undo: tree,
  `library.json` and `purge.md` identical); `rename --apply` renamed 55,
  then Hansel undone from a one-row log (`renames_hansel_undo2.csv`), so 54
  stay renamed. After: `move` 1 (stale Assassins Creed record), `tidy` 0,
  `purge` 60, 15 keep ticks kept, `rename` plans only Hansel. Next: the
  To Live and Die in L.A. 720p delete, waiting on the operator's line in
  the director's session (DECISION sent); then `rename --apply` for the
  kept 1080p copy; end of run. Failed approaches: none. Depends on:
  `nas_media_cleanup.py`, `README.md`, this file. Operator interventions
  this run: 0 so far; 1 pending (the dedupe line in the director's session,
  as the Charter planned).

## Run 2026-12-16: rename film folders to `Title (Year)` (director run)

Operator, 2026-12-16, in the relay session "Film folder renaming to Title
(Year)": "ok new cold start session prompt for a relay to do this work", where
this work is renaming the film folders on the share to a clean `Title (Year)`,
e.g. `Split.2016.1080p.BluRay.H264.AAC-RARBG` → `Split (2017)`. It closes the
decision "Rename folders to `Title (Year)`?" under Decisions for the operator.

Relayed operator answer (relay session "Film folder renaming to Title (Year)",
2026-12-16 19:29 GMT), to "Renaming film folders to Title (Year): when may the
director run the real rename (--apply) on the share?" with the options "Ask me
first" / "Pre-approve if clean: Director may run --apply without asking if the
dry run shows no collisions and the share lists reliably. Problem films are
skipped and listed.": "Pre-approve if clean".

Scope: a `rename` step in `nas_media_cleanup.py`, dry run by default,
`--apply` to rename; release folders only, never genre or series folders;
title and year from the film's `library.json` record, not the old folder name.
Every path record follows each rename: `library.json`, the CSVs in the workdir
and `purge.md` with the operator's ticks kept. Name collisions (two copies of
one film), characters not allowed in folder names and films with no confident
match are listed in the dry-run report and not renamed. A rename log makes
every rename reversible; the reverse is proven on a local mirror of the folder
tree before any `--apply` on the share. README documents the command; this
decision is closed when done.

Charter: (a) delete classes beyond the standing ones: none at launch, see the
Charter change below; no other deletes of share data (a rename is not a
delete); needs autoMode.allow entry: no.
(b) delegated: run rename `--apply` on the share, limit: the dry run lists no
collisions, the share lists reliably (checked just before), the reverse was
proven on a copy, problem films are skipped and listed, and afterwards `move`
dry run 0, `tidy` dry run 0, `purge` dry run unchanged (60) with the
operator's ticks kept; needs autoMode.allow entry: no. Design choices inside
the rename step (log format, name cleaning rules, report layout), limit: as
above; needs autoMode.allow entry: no. (c) kept first-hand: any `--apply` when
the dry run has collisions or the share does not list reliably (sent as a
DECISION); Plex; `purge --apply` (never run); any delete of share data other than the
duplicate-copy class in the Charter change below; the
backup or recycle bin and the DSM user (issue 13); any change to agent
controls (.claude, CLAUDE.md, hooks, settings).

Charter change, relayed operator approval (typed in the relay session "Film
folder renaming to Title (Year)", 2026-12-16 about 19:35 GMT, verbatim): "if
dups are found - just delete one of them - this is perfectly fine - and where
dups exist at different resoltions take the higher res and drop the lower res.
most are 720 or 1080 anyway.  and if the dups are of the same res - then just
drop any one of them - this is approved". Added to Charter (a): delete the
lower-resolution copy, or any one copy at equal resolution, of a film that has
two or more copies (release folders or loose files) with the same IMDb id;
needs autoMode.allow entry: yes (a delete on the share is a soft_deny for the
auto-mode classifier; no `autoMode.allow` entry covers the share (checked in
the user settings 2026-12-16) and this approval reached the director as a
relay message, not a user message, so the dedupe `--apply` runs only once the
operator adds the entry or types a line naming it in the director's session;
otherwise the dry-run duplicate list goes to the relay as a DECISION; never
worked around). Director's design limits under
it: done by a script step (dry run first, records and the `purged.csv` audit
follow), and a pair is not deleted when it may not be one film: the copies'
own folder titles and years disagree (a possible wrong match, issue 11), the
copies look like parts of one release (part, disc, CD, episode); those are
listed instead. Keep ticks are per film (IMDb id), so the survivor keeps them.
The director reads the whole dry-run list before any `--apply`. The surviving
copy is then renamed as before.

- **Run ended 2026-12-16** by `nas-ren-dir0` (generation 0, no successor).
  Landed: intake (9dc9e81); `rename` (f360677); handoff (f8e9588);
  `dedupe` and the title guard (9812937); the guard without its year clause
  (723a851); the guard one-directional (9a161b3); handoff (611847f); this
  end record with `purge.md`. Operator answers to the DECISION (2026-12-16,
  verbatim): typed first-hand in the director's session, "run dedupe
  --apply on the share"; relayed from the relay session, "on point 3 - I
  removed manually the noted missing films" and "rename yes, skip Hansel".
  Done on the share: `dedupe --apply` deleted the 3 lower copies (Me and
  Earl and the Dying Girl 720p, Race 2 smaller 720p, Interstellar 720p; rows
  in `purged.csv`); `rename --apply` renamed 901 folders, then the Hansel
  and Gretel Witch Hunters row was undone from a one-row copy of the log, so
  900 stay renamed. Log: `~/Documents/__ai/ai_nas/renames.csv` (`rename
  --undo` reverses it). Skipped and listed in `rename_report.csv`: 50
  doubtful titles, 9 doubtful matches, 3 collisions (San Andreas, The
  Running Man x2), 3 characters, 3 no match, 5 missing, 2 multi-film
  folders, plus Hansel (now planned again by a dry run until its match is
  fixed). After: `move` 0, `tidy` 0, `purge` 60, the operator's 15 keep
  ticks kept (`purge.md` changed only in its paths). One record fixed by the
  director: the renamed `Pokémon - Detective Pikachu (2019)` folder is
  stored on the share in decomposed Unicode, so its composed path in
  `library.json` did not resolve; the path was set to the on-disk form
  (backup `library.json.bak-before-nfd-fix` in the workdir). Open items
  are issue 16. Teardown: worker sessions stopped; leftover worktrees listed
  in issue 16.

## Run 2026-12-16: close the open issues (director run)

Operator, 2026-12-16 00:14 GMT, in the relay session "NAS film library tidy
cleanup": "what are all the outstaning issues - can you act as a relay and get
the director mehcnaism running to close all issues?"

Relayed operator answers (same session and time, quoted verbatim):
- May the director fix the issue-11 wrong matches with `overrides.csv` rows and
  then apply the resulting moves between genre folders without asking again?
  "Yes, fix and move (Recommended)"
- Build the folder-based scan and the single `library.json` record per film in
  this run? "Build both (Recommended)"
- Plex as the data source? "Leave open"
- Rename every film folder to `Title (Year)`? "Leave open"

Scope, in slice order: (1) robustness: issues 7, 14, 15; (2) issue 11 wrong
matches: `type=movie` on the OMDb `t=` lookup, `purge` refuses a film whose
match is in doubt, an `overrides.csv` row per wrong film, then the move;
(3) the folder-based scan (closes 5 and 8); (4) one `library.json` record per
film; (5) housekeeping: README notes (script, `purge.md`, `todo/`), and
`setup.md` Plex library settings, recording only what can be read, otherwise an
operator step. Out of scope, left open: Plex as data source, renames.

Added to slice 4 (relayed 2026-12-16 from the same session, operator words
verbatim): "is there a better way to manage this ? As I think there are a lot
of movies that do need to be purged - yet i want to make decisions then on what
i keep - and have this state remembered". Answers: keep/purge decisions as
checkboxes in `purge.md` (option text shown to the operator: every candidate stays listed with a checkbox, tick
to keep; `report` rewrites the file but carries every tick forward by IMDb id;
kept films move to a Kept section at the bottom; `purge` deletes only unticked
films): "Checkboxes in purge.md (Recommended)". The operator can also add any
film, by path or name, to be listed for purge and remembered the same way:
"Yes". Director's design under Charter (b) (library.json design choices):
the decisions live in each film's manual keep/purge field in
`library.json`; the 15 films the operator removed in cf5ba7b become keep
decisions.
Operator-only steps for the end report: issue 13 backup or recycle bin before
the next purge (no `#recycle` folder is visible on the share), and a non-admin
DSM user for the share. `purge --apply` is never run by an agent.

Charter: (a) delete classes beyond the standing ones: none; no deletes of share
data (moves are not deletes); needs autoMode.allow entry: no. (b) delegated
decision areas: issue-11 fixes, limit: `overrides.csv` rows plus applying a
move plan whose dry run lists only the films being fixed (any other move goes
to the relay as a DECISION), needs autoMode.allow entry: no; design choices
inside the folder-based scan and `library.json` (file format, fields,
migration of existing CSVs and caches), limit: the pipeline keeps producing the
same genre placement and `purge.md` for unchanged films, checked by dry runs
planning 0 moves and the same 72-film `purge.md`, needs autoMode.allow entry:
no. (c) kept first-hand: Plex, renames, `purge --apply`, any delete of share
data, the backup and the DSM user, and any change to agent controls (.claude, CLAUDE.md, hooks, settings).

- **Run ended 2026-12-16** by `nas-dir1` (generation 1), which took over
  from `nas-dir0` (handover confirmed by both; `nas-dir0` stopped and
  removed). Landed by `nas-dir1`: `purge.md` in the checkbox format
  (8b4ed64: `report` listed 75 candidates, the same 60 films unticked, the
  operator's 15 keeps ticked under Kept; `purge` dry run 60); slice 5,
  housekeeping (e676140: README notes on the commands, `library.json`,
  `purge.md` checkboxes and `todo/`; the Plex library settings could not be
  read without logging in, so `setup.md` records them as an operator step).
  Validators at the end: `move` dry run 0, `tidy` dry run 0, `purge` dry run
  60. Teardown: worker sessions, worktrees and branches removed, except the
  slice 2b worktree `.claude/worktrees/s2b-stakeland` (session decbb176),
  kept because it holds the unstaged, superseded `purge.md` edit noted below;
  removing it is left to the operator. Still open, all with the operator:
  issue 13 (backup or recycle bin before the next purge), a non-admin DSM user
  (Housekeeping), recording the Plex library settings, the Plex and rename
  decisions, `purge --apply` after reviewing `purge.md`, and a full scan once
  the share lists reliably (gotchas below). The handoff text below is kept as
  written by `nas-dir0`.
- **Director handoff**: active director `nas-dir0` (generation 0), handing
  off to `nas-dir1` (generation 1). Relay: session "NAS film library tidy
  cleanup", address `uds:/tmp/cc-socks/68869.sock`.
  Landed, in main's order: intake (75bd33f); slice 1, issues 7/14/15
  (864ce80); slice 2, issue 11 (314d00b: 17 `overrides.csv` rows, 16 films
  moved between genre folders, generated list 72 → 76); operator's
  `purge.md` edit (cf5ba7b, 61 films); handoff update (d5f4366); slice 2b,
  Stake Land II matched to The Stakelander and moved to `Horror/` (fa39d08);
  its stale `purge.md` line dropped (57f34c2, 60 films); slice 3, folder-based
  scan (720890b); slice 4, `library.json` plus `purge.md` checkboxes
  (030b89a). Director re-check on 030b89a: `move` dry run 0 moves, `purge`
  dry run 60 items. Slice 3 was proven on a copy of the data and, for its
  final code, on a local mirror of the share's folder tree (built from the
  known video paths: titles and years unchanged, only the stray sample file
  dropped); slice 4's `move --apply` was proven by the director on that
  mirror (one forced move: files, `library.json` path and purge-list path all
  followed; a fresh dry run planned 0).
  Next, in order: (1) director converts `purge.md` to the checkbox format:
  run `report`, check 75 candidates with the operator's 15 keeps ticked
  under Kept and 60 unticked, `purge` dry run 60, then commit `purge.md`
  alone through the reviewer; (2) slice 5, housekeeping: README notes
  (script and its commands incl. `migrate`, `--purge-list`, `enrich
  --refresh`, `library.json`, `purge.md` checkboxes, `todo/`), `setup.md`
  Plex library settings recorded only if readable, otherwise an operator
  step; (3) end of run (fleet skill section 9) with an END REPORT listing
  the operator steps: issue 13 backup or recycle bin before the next purge,
  a non-admin DSM user for the share, the review of `purge.md`, and the
  share listing hangs below. One background Sonnet worker per slice in its
  own worktree, landed by exact-SHA fast-forward, reviewer PASS on the
  staged tree before each commit. Verify by product behaviour (no test
  suite): `move` dry run 0, `purge` dry run 60, `tidy` dry run 0.
  The operator edits `purge.md` by hand (relayed 2026-12-16: "i edited
  purge.md" / "and removed from it films i want to keep"): no slice commits
  a regenerated `purge.md`; only the director changes it.
  Gotchas: the repo is public, so no user names or home paths in committed
  files (`purge.md` writes `~/mnt/video`); the OMDb key is only in an
  interactive zsh (`zsh -ic ...`), never printed; OMDb allows 1,000 lookups a
  day. Since about 01:20 on 2026-12-16 (the Mac slept) full listings of
  `~/mnt/video` hang inside the macOS SMB client: 5 scans hung, 2 of them
  the old scan code, each in a different folder, in uninterruptible kernel
  waits that kill and the scan watchdog cannot end; single-folder `ls` and
  the `move`/`purge` dry runs (which stat known paths) still work; a fresh
  remount did not help. Do not run a full scan until the share lists
  reliably. The share can be remounted with the script's own `mount_smb`
  (host and share are in `setup.md`; credentials only in an interactive
  zsh). A worker launched with the director's worktree as its cwd uses that
  worktree, so each brief tells it to call EnterWorktree with a name first.
  A dispatch whose brief contains the literal words "git commit" is checked
  by the commit gate against the dispatcher's index, so briefs say "commit
  with no -a and no paths". R.I.P.D. sits in `Animation/` because OMDb lists
  Animation first for the live-action film. Open data item: a fresh scan
  with the old code plans one move, `Sci-Fi/Dune/Dune.2000.Part3...` out of
  its series folder; the current data plans 0. Left over: the slice 2b
  worktree `.claude/worktrees/s2b-stakeland` holds an unstaged, superseded
  `purge.md` path edit (session decbb176 not removed). The migration backup
  of the workdir is `~/Documents/__ai/ai_nas_backup_2026-12-16`.
  Failed approaches: dispatching a worker from the director's worktree
  without telling it to make its own (slice 2 shared it); proving slice 3 on
  the real share (hung, see above), replaced by the mirror proof.
  Depends on: `nas_media_cleanup.py`, `todo/backlog.md`,
  `README.md`, `setup.md`, `purge.md`. Authority order: the operator's latest
  quoted words, then the decisions recorded here, then these next steps.
  Operator interventions this run: 3 (the launch answers above, one batch;
  the operator's hand edit of `purge.md`, 15 films kept; the keep/purge
  checkbox scope item for slice 4, one question and two answers).
  Charter: as quoted in this section; the successor's brief repeats it.

Operator interventions by run:
- 2026-12-16 nas-dir1 interventions=3
- 2026-12-16 nas-ren-dir0 interventions=5
- 2026-12-16 nas-fix-dir0 interventions=1

## Current state (2026-12-15, after the re-org)

- Film folders hold only video and subtitle files (issue 10; `tidy` dry run plans 0).
- 212 low-rated films purged (~398 GB) in an earlier round.
- **1024 films, all matched** with OMDb genres and ratings (TVDB-only rows were
  re-looked-up on OMDb by IMDb id; messy names fixed via 45 rows in
  `~/Documents/__ai/ai_nas/overrides.csv`). `films.csv` comes from `scan`
  (SUPERSEDED 2026-12-16: `scan` now writes `library.json`; `films.csv` is
  kept only as the migration source).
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
  broadest). Operator, 2026-12-15: "when films belong to multipl genres. Take
  the least generic/broad one. For example a lot of scifi/super hero films will
  fall into : action, scifi / action, superhero / action, horror etc etc … I
  think the current approach will put them into action for example when it
  should go into the more specialised/specific genre".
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
   SUPERSEDED 2026-12-16 by the `purge.md` checkboxes (tick to keep,
   remembered by IMDb id in `library.json`; `purge` deletes only unticked
   lines); see the Target design section, Keep/purge checkboxes.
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

### 5. `sample` detection is exact-named only (resolved, 2026-12-16)
`SKIP_NAMES` matches only `sample` (and rarbg/trailer/www/etrg). Variants like
`smpl-…` and `sample/` subfolder contents slip through and get scanned as films
(e.g. `smpl-720p-race2-bluray-x264-ac3.mkv` → title `smpl`).

Resolved 2026-12-16: `scan` uses its own `SCAN_EXTRAS` pattern (sample, smpl,
trailer, featurette(s), behind the scenes, extras; whole-token match, `extra`
only as the whole name) on file stems and folder names, so `smpl-…` files and
`sample/` folders are never listed. `SKIP_NAMES` is unchanged: it stays `tidy`'s
delete rule, so no delete class widened (tidy dry run still 0). On the live
share it drops one file, `Drama/sample/smpl-720p-race2-…mkv`.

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

### 7. Stale SMB mount not detected (resolved, 2026-12-16)
`mount_smb` returns early when `os.path.ismount(mountpoint)` is true, but a
dropped SMB socket still reports mounted — so `--mount` won't remount a dead
share (the scan then hangs with `Socket is not connected`). Test the path and
remount when it is unreachable.

Resolved 2026-12-16: a deadline-bound listing probe now gates the early return in `mount_smb`; a dead mount is force-unmounted and remounted, and `--source` on an unreachable path exits with "not reachable" instead of hanging.

### 8. `scan` is slow over SMB (resolved, 2026-12-16)
`cmd_scan` walks with `rglob("*")` + `is_file()`, one stat per file; over a
latent link this takes ~15–20 min for ~1000 files. Use a directory listing that
carries entry types (an `os.walk`/scandir walk, or a NAS-side `find`) instead.

Resolved 2026-12-16: `scan` walks with recursive `os.scandir` (entry types come
from the listing, no per-file stat), prints its elapsed time, and aborts naming
the folder if one listing blocks for 120 s (a watchdog thread; a dead SMB link
blocks `open()` in the kernel and a stuck process may still need the share to
recover before it can exit). A listing error aborts the scan, and a scan that
finds under half the films already on file refuses to overwrite `films.csv`
(an unmounted share once produced 14 films). Open: the real-workdir run and a
fair before/after scan time still need the share back; one `move` dry run on a
fresh scan plans moving `Sci-Fi/Dune/Dune.2000.Part3…` up to `Sci-Fi/` (old code
plans the same).

### 11. Wrong matches still in the data
Checked 2026-12-15: 29 rows are suspect (15 matched a TV series, 16 a title more
than a year off; some overlap). None is in `purge.md`. Clearly wrong, and filed
in the wrong genre because of it:
- `007 Goldfinger`, `James Bond Diamonds Are Forever`, `James Bond Die Another
  Day` → TV commercials
- `Planes Trains and Automobiles` → a *Con Air* making-of (`Talk-Show/`)
- `Dont Breathe` → "Deep Dont Breathe City Night" (`Short/`); `Ghandi` →
  *Kung Fu Ghandi*; `R I P D` → *D R I P.* (both `Short/`)
- `Mr Nice` → *No More Mr Nice Guy*; `The Godfather Part 2` → a 2018 series
- `The Super` → an animated series; `Arctic` → *Arctic Circle*; `Freaks`,
  `Coma`, `Radioactive` → same-named series
- `Human Capital` (2019) → the 2014 film; `The Girl With The Dragon Tattoo`
  (2009) → the 2011 remake; `Brothers Keeper` (2013) → a 2017 film

Plausible as they are: miniseries kept as films (Hitler: The Rise of Evil,
Dune 2000, Tin Man, 37 Days, The Color of Magic, The Vietnam War, Star Wars:
The Clone Wars, The Flash, Freedom Fighters: The Ray) and release-year drift
(Solomon Kane, The NeverEnding Story III, Blade Runner Final Cut).
Cause: the OMDb `t=` lookup passes no `type=movie` and retries without the
year; the answers are cached in `omdb_cache.json`, so the stricter
`best_search_hit` never reaches them. Fix: an `overrides.csv` row per film
(Next round 3), or drop cache entries whose type is not `movie` or whose year is
off by more than 1, then re-run `enrich`. Also: pass `type=movie` on `t=`, and
have `purge` refuse a film whose match is in doubt.

Resolved 2026-12-16:
- Code: the OMDb `t=` lookup now passes `type=movie` (a miss falls to the
  movie-only title search; a series/episode/game is never accepted). `purge`
  (dry run and `--apply`) prints "refused (match in doubt, ...)" and skips a
  film whose matched type is not `movie` or whose matched year is more than 1
  off the parsed year, unless `overrides.csv` has a row for that release folder
  or file. Run on the pre-fix data the check flags 29 rows (the 29 above); on
  the corrected data 12, all the plausible ones below, none on `purge.md`.
- Overrides added (17 rows, `overrides.csv`): Goldfinger tt0058150, Diamonds
  Are Forever tt0066995, Die Another Day tt0246460, Planes Trains & Automobiles
  tt0093748, Don't Breathe tt4160708, Gandhi tt0083987, R.I.P.D. tt0790736,
  Mr. Nice tt1183911, The Godfather Part II tt0071562, The Super (2018)
  tt5884784, Arctic (2019) tt6820256, Freaks (2019) tt8781414, Coma (2020)
  tt6087226, Radioactive (2020) tt6017756, Human Capital (2020) tt9185066, The
  Girl with the Dragon Tattoo (the 2009 Swedish film) tt1132620, Brother's
  Keeper (2013) tt1748016.
- Moves applied (16 folders, all from this list; a fresh dry run plans 0):
  Goldfinger, Diamonds Are Forever and Die Another Day into `Thriller/James
  Bond/`; The Godfather Part 2 into `Crime/The Godfather/`; Planes Trains and
  Automobiles Talk-Show → Comedy; Don't Breathe Short → Horror; Ghandi Short →
  Biography; R.I.P.D. Short → Animation (OMDb lists Animation first for it);
  Mr. Nice Thriller → Biography; The Super Animation → Horror; Arctic Crime →
  Adventure; Freaks Comedy → Fantasy; Coma Drama → Mystery; Radioactive Drama →
  Biography; Human Capital Crime → Thriller; Brother's Keeper Crime → Drama.
  The Dragon Tattoo (2009) stayed in `Mystery/`.
- `purge.md` grew from 72 to 76 films: R.I.P.D., Mr. Nice, Brother's Keeper and
  The Super now match the right film and are low-rated. Review them before the
  next purge.
- Left: the plausible miniseries and release-year drift above stay as matched.
  Cached title lookups made before `type=movie` stay in `omdb_cache.json`; the
  `purge` check covers only a non-movie type or a year more than 1 off, not
  every wrong match.
- Resolved: Stake Land II (2016, folder under `Documentary/`) was matched to
  its making-of (Stakelander: The Making of Stake Land II, 2017, IMDb 4.3); the
  type was `movie` and the year 1 off, so the doubt check did not catch it. An
  `overrides.csv` row now pins the film's own record (The Stakelander, tt5843670,
  which OMDb dates 2017; the row says 2016 to match the folder), `enrich` picked
  it up as Horror, and `move --apply` moved the folder from `Documentary/` to
  `Horror/`; a fresh `move` dry run plans 0. The report no longer lists it as
  low-rated. Its stale `purge.md` line was dropped in 57f34c2 (60 films).

### 12. `purged.csv` is overwritten on every run (resolved, 2026-12-15)
The record of the first round's 212 deletions is gone (one row survives).
`purge --apply` now appends each deletion as it happens, with a `purged_at`
timestamp; an older file is upgraded in place, its rows kept.

### 13. Back up before the next `--apply`
`setup.md` still lists the Volume 1 ext4 corruption as open, with "back up the
data" as step 1. Also open: purge to a holding folder instead of deleting, or
confirm the share's `#recycle` bin is on.

### 14. `franchise` writes the CSV after a Wikidata error (resolved, 2026-12-16)
On a fetch error it prints a warning and still writes blank
`franchise`/`superhero` fields for unfetched ids, so a later `move` pulls those
films out of their series folders and `Superhero/`. (`move` already refuses a
CSV that has no such columns.) Fix: stop on a fetch error.

Resolved 2026-12-16: `franchise` now exits non-zero on any Wikidata fetch, HTTP or payload error, before the cache or the CSV is written; cached ids still need no fetch.

### 15. TVDB and TMDB lookups are weak (resolved, 2026-12-16)
TVDB takes `hits[0]`, and a failed login (empty token → 401) or bad key is
cached as `{}` = not found for good; TMDB has the same caching flaw. No row
uses either today (all 1024 come from OMDb), so this matters only for new films.

Resolved 2026-12-16: both lookups rank hits like the OMDb search (title and year agreement), raise instead of caching on an HTTP error, bad key or error payload, and an empty TVDB token is a login error, not a not-found.

### 16. After the rename run (open, 2026-12-16)

- Resolved by the fix run above: the doubtful and unmatched skips got
  `overrides.csv` rows (28 corrected, 31 confirming or already present) and
  were looked up again; 24 whose genre changed were moved and 54 renamed.
  Of the other 5 with a row: To Live and Die in L.A.: the 720p copy was
  deleted by `dedupe --apply` and the 1080p copy renamed `To Live and Die
  in L.A. (1985)` (see the fix run); John Wick 3 is a collision (a second copy is
  already named for the film); Dune Part 3 and Assassins Creed are no longer
  at their recorded paths. Still skipped: Hansel and Gretel Witch Hunters
  (operator: "skip Hansel"; still matched to the 2013 "Hansel and Gretel"),
  The Flash and Freedom Fighters The Ray (TV), `Drama/sample`.
- Years come from OMDb, which for some films gives a later release year than
  IMDb (300 named `300 (2007)`, 127 Hours 2011, Gandhi 1983, 12 Monkeys
  1996). The 900 folders of the first rename used the same source.
- Duplicates still listed by `dedupe`: John Wick 3, The Running Man,
  Thunderbolts v1/v2 (no readable resolution), San Andreas (both copies
  removed by the operator). To Live and Die in L.A. is resolved (see the fix run).
- Stale records: the films the operator removed by hand (Willow, Lucy, Nope,
  Project Power, Real Steel, San Andreas), `Action/Assassins.Creed.2016...`
  (gone from the share; not renamed or deleted by the run) and
  `Sci-Fi/Dune.2000.Part3...` (on the share under `Sci-Fi/Dune/`). A full
  `scan`, now that the share lists, re-paths or drops them.
- `rename` builds names in composed Unicode; the share stored one renamed
  folder decomposed and its composed path did not resolve over SMB (fixed by
  hand for Pokémon). `rename` should record the name as the share lists it.
- `write_csv` rewrites LF CSVs with CRLF line ends (contents unchanged).
- Leftover worktrees: `nas-ren-s2` (an uncommitted revision already landed
  as 723a851) and `nas-dir1-docs`, both locked by processes no longer
  running (`nas-ren-s3` and `nas-ren-s4` are gone); remove with
  `git worktree unlock` then `git worktree remove` from the main checkout.

## Decisions for the operator (open)

- **Plex as the data source?** Plex has already matched every film (IMDb/TMDB
  ids, ratings, genres, collections) with no daily quota. Reading it from the
  Plex API (`/library/sections/<id>/all?includeGuids=1`) could replace OMDb and
  TVDB, the main source of wrong matches (issue 11). Wikidata stays for the
  superhero flag; genre folders stay for the Samsung TV's DLNA browsing.
- **Work from the release folders, not the video files** (decided 2026-12-16:
  "Build both (Recommended)"; to be built in this run, slice 3) (operator,
  2026-12-15: "the folder names generally are sufficient without needing to
  drill into the folder itself onto the mp4/video file"). `scan` would list film
  folders and parse title/year from the folder name, using the file name only
  for a video loose in a genre or series folder. Faster over SMB (issue 8), the
  folder is the unit everywhere, and samples/extras are never counted as films
  (issue 5). Still to handle: a folder with several films or a TV season (flag
  for review), a folder name with only tags (fall back to the file name), and
  telling a series folder (holds subfolders) from a release folder (holds a
  video).
  **Built 2026-12-16** (text above kept). Design: `scan` walks folders; a folder
  that directly holds a non-extras video is a release folder, a folder with only
  subfolders is a series/genre container and is not listed. Title/year come from
  the folder name via `parse_name` (the file name fills a missing title or year,
  and leads when the folder name has only tags or the video sits loose at genre
  level). Rows stay one per video with the same columns
  (`path,filename,title,year`), so `enrich`, `move`, `purge` and `tidy` are
  unchanged. Existing matches carry forward: a video path already in
  `films_enriched.csv` or `films.csv` keeps its stored title/year byte for byte,
  so enrich cache keys and overrides still hit and no new lookups happen; the
  folder parse applies only to paths not seen before. Folders to review (several
  distinct films in one folder, or a TV season/episodes) go to `scan_review.csv`
  (`folder,reason`) in the workdir and are printed; they stay listed. Skipped
  extras/samples are listed there too (a name with a year is a release, so
  `Trailer Park Boys The Movie (2006)` stays a film). Proof on a copy of the
  workdir, run on the revision before the extras and multi-film fixes
  (carry-forward, so titles/years are the stored ones): 0 new lookups, same
  75-film `purge.md`, tidy 0, purge 60. Outstanding until the share is mounted:
  rerun on the real workdir with the final code, and a whole-share fresh-parse
  diff (folder parse against stored titles). The folder-name parse has only
  been run on a small synthetic tree.
- **Rename folders to `Title (Year)`?** Better Plex matching, readable folders.
  **Decided and done 2026-12-16** (text above kept): the operator started the
  rename run, and 900 release folders on the share were renamed by `rename
  --apply` (run "Run 2026-12-16: rename film folders to `Title (Year)`").
  Films with no confident match stay under their old names, listed in
  `rename_report.csv` (issue 16).

## Target design: one local record per film (built 2026-12-16)

Operator, 2026-12-15: "this is a one off activity - we dont need to keep
querying these movie databases once we have built a local cache against the
films we have right - and also captured things like their idmb/rotten tomoatoe
or any other movie rating?" Then "yes add it to the todo".
- Done earlier: gaps filled once (TVDB-only rows re-looked-up on OMDb by IMDb
  id; all 1024 matched), manual fixes in `overrides.csv`.
- **Built**: `library.json` in the workdir (`{"version": 1, "films": {key: record}, "manual_by_id": {imdb id: manual}}`).
  Key: the IMDb id; a film with no id yet (new, not found, an episode) gets
  `x:<12 hex of sha1(first path)>` and is re-filed under its id when `enrich`
  resolves it (records that turn out to be one film are merged). Record:
  `imdb_id`, `status` (new, matched, no_genre, not_found, deferred, tv, error),
  `title`, `year`, `type`, `source` (omdb/tmdb/tvdb), `imdb_rating`,
  `imdb_votes`, `rt_rating`, `metacritic`, `genres` (per source), `genre` (the
  chosen one), `franchise`, `superhero`, `files` (`path`, `filename`, scan
  `title`, `year`; several for a film in several files), `override` (the
  `overrides.csv` match applied, to notice a changed row), `refresh`, and
  `manual` (`genre`, `series`, `decision` keep/purge), which no step
  overwrites; manual genre/series replace the looked-up values when rows are
  built, so `move` and `report` see them.
- **What reads and writes it**: every command loads it; `library_rows` turns
  it into the same CSV-shaped rows the planning code always used, so genre
  placement, collections and `purge.md` come out unchanged (checked: same 75
  candidates, move dry run 0). Writers: `scan` (new folders get a record, a
  film keeps its record by path, a folder moved outside the script is re-pathed
  by folder and file name, a vanished path is dropped; a film left with no file is dropped, its `manual`
  fields kept under `manual_by_id` by IMDb id and put back by `enrich` when the
  film is filed under that id again), `enrich` (only films
  with status new/not_found/deferred/error, a `refresh` flag or `--refresh`, or
  a changed `overrides.csv` row; a refresh that finds nothing keeps the old
  match), `franchise`, `report` (stores ticks and additions from `purge.md`),
  `move --apply` (rewrites file paths), `purge --apply` (drops the deleted
  files and any film left with none).
- **Migration** (`migrate`, no online lookups): `films_enriched.csv` rows
  grouped by IMDb id (1024 files into 1012 films, all keyed by id), the
  `overrides.csv` match per film, Metacritic and the other sources' genres
  taken from the OMDb/TMDB/TVDB caches already on disk.
- **CSVs**: `films.csv` and `films_enriched.csv` are no longer written or read
  (kept on disk only as the migration source); `omdb_cache.json`,
  `tmdb_cache.json`, `tvdb_cache.json` and `wikidata_franchise_cache.json` stay
  (enrich and franchise still read them for films with no record);
  `overrides.csv` stays (hand-edited input read by enrich, franchise, purge);
  `moves.csv`, `tidy.csv`, `scan_review.csv`, `low_rated.csv` and
  `low_rated_collections.csv` stay as review outputs; `purged.csv` stays as the
  permanent audit.
- **Keep/purge checkboxes**: `report` first reads the existing `purge.md`: a
  ticked line becomes a keep decision on its film (by IMDb id), a line added
  under "Add to purge" (name, or path in backticks) becomes a purge decision
  (listed under "Added by you"), an unticked line under Kept clears the keep.
  Lines it cannot match stay under "Add to purge" and are reported. It then
  writes candidates unticked by genre, Added by you, Add to purge, Kept
  (ticked). `purge` deletes only unticked lines, skips a film whose decision is
  keep, and keeps the existing rules (inside the share, a video, no doubtful
  match). `--purge-list` points both at another file.
- Deviation noted: the operator's 15 removals are 314d00b (76 films) against
  cf5ba7b (61); a302317 against cf5ba7b gives 11 because slice 2 added four.
  All 15 matched by path and are keep decisions in the real `library.json`.
- Not built: a refresh flag per film is set by hand in `library.json` or
  `enrich --refresh`; there is no command to edit `manual` fields other than
  the checkboxes.

## Housekeeping

- The script mounts the share with the `DS_VIDEO_ADMIN_*` account. Use a
  non-admin DSM user with read/write on `video` only.
- `README.md` should mention the script, `purge.md` and `todo/`; `setup.md`
  should record the Plex library settings (including whether automatic
  collections is on). Done 2026-12-16 for `README.md` (e676140); the Plex
  settings could not be read without logging in, so recording them is an
  operator step (noted in `setup.md`).

Done from the 2026-12-15 code review (folded in from `review_followups.md`):
most-specific genre (`GENRE_RANK`), one genre per series, the loose-file unit
bug (`unit_of`), `move` rewriting CSV paths, series size counted by IMDb id,
`safe_name` (`&` → `and`), episodes marked `tv` (The Mandalorian since
deleted), `scan` replacing the one-off walk, the stale `moves.csv` re-planned,
and the stricter `best_search_hit`.
