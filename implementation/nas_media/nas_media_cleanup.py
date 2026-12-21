#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["requests>=2.31", "openpyxl>=3.1"]
# ///
"""NAS media cleanup: one file, films.xlsx, says which films are on the share, how
they rate and which to purge.

films.xlsx lives in the workdir. Columns: location,title,rating,rt_rating,imdb_id,keep
(rating is IMDb, rt_rating the Rotten Tomatoes critics score or - if OMDb has none).
One row per film folder: `location` is the folders above the film folder, relative
to the share root (e.g. `Action` or `Thriller/James Bond`; the top one is the genre),
`title` is the film's folder name, so the folder is root/location/title; `keep` is
keep, purge or blank.

  scan    list the share (read-only): add a row for each new film folder, re-path
          a row whose folder now sits under another genre, drop rows whose folder
          is gone, and print what changed.
  lookup  fill in imdb_id, rating and rt_rating from OMDb (key: $OMDB_API_KEY)
          for rows missing any. A wrong match is fixed by editing the imdb_id.
  purge   delete the folders of the rows whose keep is purge; dry run unless
          --apply.

The share root defaults to ~/mnt/video (option --root).

Examples:
  uv run implementation/nas_media/nas_media_cleanup.py scan
  uv run implementation/nas_media/nas_media_cleanup.py lookup
  uv run implementation/nas_media/nas_media_cleanup.py purge
"""

import argparse
import os
import re
import shutil
import sys
import threading
import time
import unicodedata
from pathlib import Path

import openpyxl
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

VIDEO_EXTS = {".mp4", ".mkv", ".mk3d", ".avi", ".mov", ".m4v", ".wmv", ".flv", ".ts", ".m2ts",
              ".mpg", ".mpeg", ".webm", ".divx", ".vob", ".iso", ".rmvb", ".3gp"}
OMDB_URL = "https://www.omdbapi.com/"

# OMDb returns HTTP 200 with a JSON error body; only some of these mean the film
# really is absent. A quota error (or a bad key) must stop the run, not count as
# "not found".
QUOTA_ERRORS = re.compile(r"request limit|limit reached|too many requests|rate limit|invalid api key", re.I)


class OmdbQuotaError(Exception):
    """OMDb refused the request because the daily/key quota is spent."""


# The workdir holds films.xlsx (and an old films.csv until it is converted); it lives outside the repo.
DEFAULT_WORKDIR = Path.home() / "Documents" / "__ai" / "ai_nas"
FILMS_FILE = "films.xlsx"
FIELDS = ["location", "title", "rating", "rt_rating", "imdb_id", "keep"]
FIELDS_V5 = ["location", "title", "rating", "imdb_id", "keep"]  # workbook header before rt_rating
OLD_FIELDS = ["movie", "location", "rating", "imdb_id", "keep"]  # old header, converted once
OLD_FILE = "films.csv"


# Release/quality tags that mark the end of the title.
JUNK = re.compile(
    r"\b(?:1080p|720p|480p|2160p|4k|uhd|bluray|blu-?ray|brrip|bdrip|web-?dl|webrip|web|hdtv|"
    r"dvdrip|dvd|remux|x264|x265|h\.?264|h\.?265|hevc|avc|aac\d?|ac3|eac3|ddp?\d?|dts(?:-hd)?|"
    r"truehd|atmos|hdr10\+?|hdr|sdr|10bit|8bit|proper|repack|extended|unrated|remastered|"
    r"directors?\.?cut|multi|dual|dubbed|subbed|imax|yts|rarbg)\b",
    re.I,
)
YEAR_IN_PARENS = re.compile(r"\(((?:19|20)\d{2})\)")
YEAR_ANY = re.compile(r"\b((?:19|20)\d{2})\b")
# Side-files bundled with a release (watermarks, samples) - not the film itself.
SKIP_NAMES = re.compile(r"^(?:sample|rarbg(?:\.com)?|trailer|www(?:\.\w+)?|etrg|-+)$", re.I)
# Sample/trailer/extras file stems or folder names. Matched against a whole
# lowercased stem or folder name; "extra" counts only as the entire name.
SCAN_EXTRAS = re.compile(
    r"(?:.*[-._ ])?(?:sample|smpl|trailer|featurettes?|behind[-._ ]the[-._ ]scenes|extras)(?:[-._ ].*)?|extra",
    re.I,
)
# A TV episode file (S01E02) or a season folder (Season 1, S01) is not a film.
SCAN_TV = re.compile(r"s\d{1,2}e\d{1,3}|season[ ._-]?\d+", re.I)


def parse_name(stem: str) -> tuple[str, str | None]:
    """Best-effort split of a filename into (title, year)."""
    s = re.sub(r"\s+", " ", stem.replace("_", " ").replace(".", " ")).strip()
    m = YEAR_IN_PARENS.search(s)
    if m:
        year, title = m.group(1), s[: m.start()]
        if not title.strip():  # year leads the name; the title follows it
            title = s[m.end():]
    else:
        cut, year = len(s), None
        j = JUNK.search(s)
        if j:
            cut = j.start()
        # Years before the release tags; take the last one as the release year.
        # A leading number is part of the title (e.g. "1917", "2001 A Space Odyssey").
        years = [m for m in YEAR_ANY.finditer(s) if m.start() < cut]
        if years:
            cut, year = years[-1].start(), years[-1].group(1)
        title = s[:cut]
        if not title.strip():  # name is only tags; keep whatever leads the name
            title = s[: j.start()] if j else s
            year = None
    title = re.sub(r"\s+", " ", title).strip(" -–—_.:[]()")
    return title, year


def is_scan_extra(name: str) -> bool:
    """True for a sample/trailer/extras file stem or folder name. A name that
    carries a year is a release (e.g. "Trailer Park Boys (2006)"), so there the
    extras word only counts after the last year ("Film.1989.sample")."""
    name = name.strip()
    if not SCAN_EXTRAS.fullmatch(name):
        return False
    years = list(YEAR_ANY.finditer(name))
    if not years:
        return True
    return bool(SCAN_EXTRAS.fullmatch(name[years[-1].end():].strip(" -._()[]")))


def nfc(s: str) -> str:
    """Names compare Unicode-normalised: a share may hand back NFD, the workbook NFC."""
    return unicodedata.normalize("NFC", s)


def video_key(stem: str) -> tuple[str, str]:
    title, year = parse_name(stem)
    return title.lower(), year or ""


# ------------------------------------------------------------------ the share

def build_session() -> requests.Session:
    session = requests.Session()
    retry = Retry(total=4, backoff_factor=1.0, status_forcelist=[429, 500, 502, 503, 504])
    session.mount("https://", HTTPAdapter(max_retries=retry))
    session.headers["User-Agent"] = "nas_media_cleanup/1.0"
    return session


def resolve_root(args) -> Path:
    root = Path(args.root).expanduser()
    state = probe_dir(root)
    if state == "missing":
        sys.exit(f"error: share root not found: {root}")
    if state != "ok":
        sys.exit(f"error: share root not reachable (stale mount?): {root}")
    return root


def probe_dir(path, timeout: float = 5) -> str:
    """Is `path` a listable folder? Never blocks past `timeout` seconds.

    A dropped SMB share can hang a plain stat or listdir for minutes, so the
    listing runs in a daemon thread that is abandoned if it overruns. Returns
    "ok", "missing" (not there / not a folder), "dead" (the filesystem errored,
    e.g. socket not connected) or "timeout".
    """
    out: list[str] = []

    def work():
        try:
            os.listdir(path)
            out.append("ok")
        except (FileNotFoundError, NotADirectoryError):
            out.append("missing")
        except OSError:
            out.append("dead")

    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(timeout)
    return out[0] if out else "timeout"


# ---------------------------------------------------------------------- films.xlsx

def workdir_of(args) -> Path:
    d = Path(args.workdir).expanduser()
    d.mkdir(parents=True, exist_ok=True)
    return d


def _cell(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def _convert(header: list, rows: list[list], p: Path) -> list[dict]:
    if header == OLD_FIELDS:  # old header: movie is now title
        header = ["title" if h == "movie" else h for h in header]
    elif header not in (FIELDS, FIELDS_V5):
        sys.exit(f"error: {p} must have exactly the columns {','.join(FIELDS)}")
    out = [dict(zip(header, row)) for row in rows]
    for r in out:
        r.setdefault("rt_rating", "")
    return out


def film_path(r: dict) -> str:
    """The film folder relative to the share root: location/title."""
    return nfc(r["location"]) + "/" + nfc(r["title"])


def load_films(workdir: Path, create: bool = False) -> list[dict]:
    p = workdir / FILMS_FILE
    if p.exists():
        wb = openpyxl.load_workbook(p, read_only=True)
        try:
            data = [[_cell(v) for v in r] for r in wb.worksheets[0].iter_rows(values_only=True)]
        finally:
            wb.close()
        data = [r for r in data if any(r)]
        if not data:
            sys.exit(f"error: {p} is empty")
        return _convert(data[0], [(r + [""] * len(data[0]))[:len(data[0])] for r in data[1:]], p)
    old = workdir / OLD_FILE
    if old.exists():  # one-time migration; the next save writes films.xlsx
        import csv
        with old.open(newline="", encoding="utf-8") as fh:
            reader = csv.reader(fh)
            header = next(reader, [])
            return _convert(header, [(r + [""] * len(header))[:len(header)] for r in reader if any(r)], old)
    if create:
        return []
    sys.exit(f"error: {p} is missing - run `scan` first")


def save_films(workdir: Path, rows: list[dict]) -> None:
    target = (workdir / FILMS_FILE).resolve()  # keep films.xlsx a link into Drive
    tmp = target.with_name("films.tmp.xlsx")
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(FIELDS)
    for r in sorted(rows, key=lambda r: (r["location"].lower(), r["title"].lower())):
        ws.append([r[k] for k in FIELDS])
    wb.save(tmp)
    tmp.replace(target)


# --------------------------------------------------------------------------- scan

SCAN_DIR_DEADLINE = 120  # seconds one folder listing may take before the scan aborts
_SCAN_WATCH: dict = {"path": "", "t": 0.0}


def _scan_watchdog() -> None:
    """A dead SMB link blocks a listing in the kernel and no exception ever comes.
    This thread is independent of the walk: if one folder takes longer than the
    deadline it names the folder and ends the process (non-zero) so the scan
    never hangs; films.xlsx is only written after a complete walk."""
    while True:
        time.sleep(5)
        if _SCAN_WATCH["t"] and time.monotonic() - _SCAN_WATCH["t"] > SCAN_DIR_DEADLINE:
            sys.stderr.write(f"error: listing {_SCAN_WATCH['path']} did not finish in "
                             f"{SCAN_DIR_DEADLINE}s (share stalled?); scan aborted, "
                             f"films.xlsx not written\n")
            sys.stderr.flush()
            os._exit(2)


def _scan_dir(path: str, out: list, extras: list) -> None:
    """Depth-first os.scandir walk. Entry types come from the directory listing,
    so there is no per-file stat (slow over SMB). Appends (dir, [video names])
    for every folder that directly holds a film video."""
    _SCAN_WATCH["path"], _SCAN_WATCH["t"] = path, time.monotonic()
    try:
        with os.scandir(path) as it:
            entries = sorted(it, key=lambda e: e.name)
    except OSError as exc:
        sys.exit(f"error: cannot list {path}: {exc}; scan aborted, films.xlsx not written")
    vids, subs = [], []
    for e in entries:
        if e.name.startswith("."):
            continue
        if e.is_dir(follow_symlinks=False):
            subs.append(e)
        elif Path(e.name).suffix.lower() in VIDEO_EXTS:
            stem = Path(e.name).stem.strip()
            if SKIP_NAMES.match(stem) or is_scan_extra(stem):
                extras.append(e.path)
                continue
            vids.append(e.name)
    if vids:
        out.append((path, vids))
    for e in subs:
        if is_scan_extra(e.name):
            extras.append(e.path)
            continue
        _scan_dir(e.path, out, extras)


def cmd_scan(args) -> None:
    t0 = time.monotonic()
    root = resolve_root(args)
    workdir = workdir_of(args)
    films = load_films(workdir, create=True)
    folders: list = []
    extras: list = []
    threading.Thread(target=_scan_watchdog, daemon=True).start()
    _scan_dir(str(root), folders, extras)
    _SCAN_WATCH["t"] = 0.0  # walk finished: stand the watchdog down
    found, review = {}, [(x, "skipped as extras/sample") for x in extras]
    multi = set()  # folders with several films: no new row, but an existing row stays
    for d, vids in folders:
        folder = Path(d)
        if folder == root or folder.parent == root:
            review.append((d, "loose video in the root or a genre folder"))
            continue
        if len({video_key(Path(v).stem) for v in vids if parse_name(Path(v).stem)[0]}) > 1:
            review.append((d, "several distinct films in one folder (existing row kept)"))
            multi.add(nfc(folder.relative_to(root).as_posix()))
            continue
        if SCAN_TV.search(folder.name) or any(SCAN_TV.search(v) for v in vids):
            review.append((d, "TV season/episodes"))
            continue
        rel = nfc(folder.relative_to(root).as_posix())
        found[rel] = (nfc(Path(rel).parent.as_posix()), folder.name)
    # A share that is mounted but half-empty must not be taken for the whole share.
    if films and len(found) < len(films) / 2:
        sys.exit(f"error: scan found only {len(found)} film folders but films.xlsx has {len(films)} rows; "
                 f"share looks empty or partly unreachable; films.xlsx not written")
    have = {film_path(r) for r in films}
    new = sorted(loc for loc in found if loc not in have)
    stale = [r for r in films if film_path(r) not in found and film_path(r) not in multi]
    # A stale row whose folder name now sits under another genre is moved, not dropped.
    by_name: dict = {}
    for loc in new:
        by_name.setdefault(nfc(found[loc][1]), []).append(loc)
    repathed, dropped, dropped_rows = [], [], []
    for r in stale:
        cands = by_name.get(nfc(r["title"]), [])
        if len(cands) == 1:
            repathed.append((film_path(r), cands[0]))
            r["location"] = found[cands[0]][0]
            new.remove(cands[0])
            by_name.pop(nfc(r["title"]))
        else:
            dropped.append(film_path(r))
            dropped_rows.append(r)
    films = [r for r in films if not any(r is d for d in dropped_rows)]
    for loc in new:
        films.append({"location": found[loc][0], "title": found[loc][1],
                      "rating": "", "rt_rating": "", "imdb_id": "", "keep": ""})
    films.sort(key=lambda r: (nfc(r["location"]).lower(), nfc(r["title"]).lower()))
    save_films(workdir, films)
    print(f"scanned {len(found)} film folders under {root} in {time.monotonic() - t0:.1f}s; "
          f"{len(new)} added, {len(repathed)} re-pathed, {len(dropped)} dropped; "
          f"{len(films)} rows in {workdir / FILMS_FILE}")
    for loc in new:
        print(f"  added: {loc}")
    for old, loc in repathed:
        print(f"  re-pathed: {old} -> {loc}")
    for loc in dropped:
        print(f"  dropped: {loc}")
    for d, why in review:
        print(f"  review: {d} ({why})")


# ------------------------------------------------------------------------- lookup

def is_quota_error(data: dict) -> bool:
    return data.get("Response") == "False" and bool(QUOTA_ERRORS.search(data.get("Error", "")))


def _norm_title(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower().replace("&", "and"))


def best_search_hit(hits, title, year):
    """Pick the best OMDb search hit - never blindly the first.

    The search endpoint returns the same-named series, a making-of or a fan cut
    ahead of the film (e.g. "The Amazing Spiderman 2 Webb Cut" for "The Amazing
    Spiderman"), so rank by: a film beats a series/game; an exact title beats a
    prefix match; the year then has to line up; the shorter title wins ties.
    """
    if not hits:
        return None
    want = _norm_title(title)

    def plausible(h):
        if (h.get("Type") or "").lower() != "movie":
            return False
        got = _norm_title(h.get("Title"))
        # Only a near-identical title qualifies; a junk hit (a podcast episode that
        # merely embeds the title) is longer by far and is rejected here.
        if not (got == want
                or (got.startswith(want) and len(got) - len(want) <= 4)
                or (want.startswith(got) and len(want) - len(got) <= 4)):
            return False
        if year and not (h.get("Year") or "").startswith(str(year)):
            return False
        return True

    films = [h for h in hits if plausible(h)]
    if not films:
        return None

    def score(h):
        got = _norm_title(h.get("Title"))
        title_rank = 0 if got == want else 1
        year_rank = 0 if (year and (h.get("Year") or "").startswith(str(year))) else 1
        return (title_rank, year_rank, len(got))

    return min(films, key=score)


def omdb_get(session, params: dict) -> dict:
    data = session.get(OMDB_URL, params=params, timeout=20).json()
    if is_quota_error(data):
        raise OmdbQuotaError(data.get("Error", "quota error"))
    return data


def omdb_lookup(session, apikey, title, year, cache) -> dict:
    """OMDb match for a title and year; `cache` is a dict that lives for this run only."""
    key = f"{title.lower()}|{year or ''}"
    if key in cache:
        return cache[key]
    # type=movie: the title lookup must never answer with a same-named series, episode
    # or game; a miss falls through to the title search, which also takes movies only.
    params = {"apikey": apikey, "t": title, "type": "movie", "plot": "short"}
    if year:
        params["y"] = year
    data = omdb_get(session, params)
    if data.get("Response") == "False" and year:  # retry without the year
        params.pop("y")
        data = omdb_get(session, params)
    if data.get("Response") == "False":  # last resort: title search, best hit wins
        found = omdb_get(session, {"apikey": apikey, "s": title})
        hit = best_search_hit(found.get("Search"), title, year)
        if hit:
            data = omdb_get(session, {"apikey": apikey, "i": hit["imdbID"], "plot": "short"})
    cache[key] = data
    return data


def omdb_by_id(session, apikey, imdb_id, cache) -> dict:
    """Exact OMDb lookup by IMDb id; `cache` lives for this run only."""
    key = f"id|{imdb_id}"
    if key not in cache:
        cache[key] = omdb_get(session, {"apikey": apikey, "i": imdb_id, "plot": "short"})
    return cache[key]


def extract(data: dict):
    """IMDb rating from an OMDb response, or None."""
    v = data.get("imdbRating")
    return None if v in (None, "N/A", "") else v


def extract_rt(data: dict) -> str:
    """Rotten Tomatoes critics score (e.g. "91%") from an OMDb response, or "-" if none."""
    for x in data.get("Ratings") or []:
        if x.get("Source") == "Rotten Tomatoes" and x.get("Value"):
            return x["Value"]
    return "-"


def cmd_lookup(args) -> None:
    apikey = args.apikey or os.environ.get("OMDB_API_KEY")
    if not apikey:
        sys.exit("error: set $OMDB_API_KEY (or pass --apikey)")
    workdir = workdir_of(args)
    films = load_films(workdir)
    session, cache = build_session(), {}
    todo = [r for r in films
            if not r["imdb_id"] or not r["rating"] or not r["rt_rating"] or (args.refresh and r["imdb_id"])]
    done = missing = 0
    try:
        for r in todo:
            if r["imdb_id"]:
                data = omdb_by_id(session, apikey, r["imdb_id"], cache)
            else:
                title, year = parse_name(r["title"])
                data = omdb_lookup(session, apikey, title, year, cache)
            if data.get("Response") == "False":
                missing += 1
                print(f"  not found: {r['title']} ({data.get('Error', '')})")
                continue
            if not r["imdb_id"]:
                r["imdb_id"] = data.get("imdbID", "")
            rating = extract(data)
            if rating and (not r["rating"] or args.refresh):
                r["rating"] = rating
            r["rt_rating"] = extract_rt(data)
            done += 1
            time.sleep(args.sleep)
    except OmdbQuotaError as exc:
        print(f"stopped: OMDb quota ({exc}); run lookup again later", file=sys.stderr)
    finally:
        save_films(workdir, films)
    print(f"looked up {done} of {len(todo)} rows, {missing} not found; wrote {workdir / FILMS_FILE}")


# -------------------------------------------------------------------------- purge

def videos_under(folder: Path) -> list[Path]:
    return [f for f in folder.rglob("*")
            if f.is_file() and not f.name.startswith(".") and f.suffix.lower() in VIDEO_EXTS
            and not SKIP_NAMES.match(f.stem.strip()) and not is_scan_extra(f.stem)]


def purge_refusal(r: dict, root: Path, others: list[str]) -> str:
    """Why a purge row must not be deleted, or '' when it is safe."""
    if not r["location"].strip() or not r["title"].strip():
        return "location is not a path inside the root"
    loc = Path(film_path(r))
    if loc.is_absolute() or ".." in loc.parts:
        return "location is not a path inside the root"
    target = root / loc
    if root.resolve() not in target.resolve().parents:
        return "outside the root"
    if len(loc.parts) < 2:
        return "genre or root folder"
    mine = nfc(loc.as_posix())
    if any(o.startswith(mine + "/") for o in others):
        return "ancestor of another row"
    if mine in others:
        return "same location as another row"
    if any(SCAN_TV.search(p) for p in loc.parts):
        return "TV path"
    if not target.is_dir():
        return "not a folder"
    vids = videos_under(target)
    if not vids:
        return "no video in it"
    if len({video_key(v.stem) for v in vids if parse_name(v.stem)[0]}) > 1:
        return "several films"
    return ""


def cmd_purge(args) -> None:
    workdir = workdir_of(args)
    root = resolve_root(args)
    films = load_films(workdir)
    rows = [r for r in films if r["keep"] == "purge"]
    if not rows:
        sys.exit("error: no rows with keep=purge in films.xlsx")
    locs = [film_path(r) for r in films]
    deep = sum(1 for r in rows if len(Path(film_path(r)).parts) >= 2)
    todo = []
    for r in rows:
        mine = film_path(r)
        others = list(locs)
        others.remove(mine)             # one copy of this row's own location
        why = purge_refusal(r, root, others)
        if why:
            print(f"  refused: {why}: {film_path(r)}")
        elif not (root / film_path(r)).exists():
            print(f"  skip (missing on share): {film_path(r)}")
        else:
            todo.append(r)
    if deep == len(rows):
        print(f"check: all {len(rows)} purge locations are at least two levels below the root")
    else:
        print(f"check FAILED: {len(rows) - deep} of {len(rows)} purge locations are less than "
              f"two levels below the root")
    if not args.apply:
        print(f"dry run: {len(todo)} folders would be permanently deleted")
        for r in todo:
            print(f"  {film_path(r)}  (imdb {r['rating'] or '-'}, rt {r['rt_rating'] or '-'})")
        print("re-run with --apply to delete")
        return
    done = 0
    for r in todo:
        shutil.rmtree(root / film_path(r))
        films.remove(r)
        save_films(workdir, films)      # the file forgets exactly what was deleted
        print(f"  deleted {film_path(r)}")
        done += 1
    print(f"deleted {done} folders")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--root", default=str(Path.home() / "mnt" / "video"),
                   help="share root (default ~/mnt/video)")
    p.add_argument("--workdir", default=str(DEFAULT_WORKDIR),
                   help="where films.xlsx lives (default ~/Documents/__ai/ai_nas)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("scan", help="sync films.xlsx with the film folders on the share (read-only)")
    s.set_defaults(func=cmd_scan)

    lk = sub.add_parser("lookup", help="fill in imdb_id, rating and rt_rating from OMDb")
    lk.add_argument("--refresh", action="store_true", help="look up the ratings (IMDb and Rotten Tomatoes) of every row with an imdb_id again")
    lk.add_argument("--apikey", help="OMDb key (default: $OMDB_API_KEY)")
    lk.add_argument("--sleep", type=float, default=0.2, help="seconds between lookups")
    lk.set_defaults(func=cmd_lookup)

    pg = sub.add_parser("purge", help="permanently delete the folders of the rows with keep=purge")
    pg.add_argument("--apply", action="store_true", help="actually delete (default is a dry run)")
    pg.set_defaults(func=cmd_purge)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
