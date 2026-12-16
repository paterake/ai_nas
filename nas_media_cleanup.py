#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["requests>=2.31"]
# ///
"""NAS media cleanup: rate films with OMDb and sort them into genre folders.

Pipeline. Each step is a subcommand and reads the previous step's output:

  scan      list video files under the source folder, parse title/year  -> films.csv
  enrich    resolve identity, ratings and genre via OMDb, then TMDB/TVDB -> films_enriched.csv
  franchise tag each film with its Wikidata film-series franchise and
            superhero flag, keyed on its IMDb id, via its own cache -> films_enriched.csv
  report    list low-rated films for review    -> purge.md (in this repo) + low_rated.csv
            (films in a trilogy/box set are held back separately)
  tidy      strip everything but video and subtitle files from each
            film folder                                               -> tidy.csv
  move      move films into <dest>/<Genre>/<folder> (a franchise shared by
            several films nests under its genre; superhero films land in
            <dest>/Superhero/); dry-run unless --apply                -> moves.csv
  purge     delete the films still listed in purge.md (dry-run unless --apply)
            and append each deletion to                                -> purged.csv

Examples:
  uv run nas_media_cleanup.py scan  --source /Volumes/video
  uv run nas_media_cleanup.py enrich                          # uses $OMDB_API_KEY
  uv run nas_media_cleanup.py franchise                       # uses Wikidata (no key)
  uv run nas_media_cleanup.py report
  uv run nas_media_cleanup.py tidy --source /Volumes/video                 # dry run
  uv run nas_media_cleanup.py tidy --source /Volumes/video --apply
  uv run nas_media_cleanup.py move --dest /Volumes/video                   # dry run
  uv run nas_media_cleanup.py move --dest /Volumes/video --apply

To let the script mount the share itself instead of passing --source, store the
credentials with secret-set DS_VIDEO_ADMIN_USER / DS_VIDEO_ADMIN_PASS, then pass
--mount along with --host and --share (or export NAS_SMB_HOST / NAS_SMB_SHARE).
"""

import argparse
import csv
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

VIDEO_EXTS = {".mp4", ".mkv", ".mk3d", ".avi", ".mov", ".m4v", ".wmv", ".flv", ".ts", ".m2ts",
              ".mpg", ".mpeg", ".webm", ".divx", ".vob", ".iso", ".rmvb", ".3gp"}
OMDB_URL = "https://www.omdbapi.com/"

# OMDb returns HTTP 200 with a JSON error body; only some of these mean the film
# really is absent. Quota/limit errors (and a bad key) must not be cached as
# "not found" - they should be retried on a later run instead.
QUOTA_ERRORS = re.compile(r"request limit|limit reached|too many requests|rate limit|invalid api key", re.I)


class OmdbQuotaError(Exception):
    """OMDb refused the request because the daily/key quota is spent."""


# Runtime outputs (the CSV working files and the per-provider lookup caches) live
# in the dataplane, not in the repo. The caches mean each film is looked up once
# and reused on later runs.
DEFAULT_WORKDIR = Path.home() / "Documents" / "__ai" / "ai_nas"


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
# Subtitles are kept: a subtitle file (any name) or a folder of them.
SUBTITLE_EXTS = {".srt", ".sub", ".ass", ".ssa", ".vtt", ".idx", ".sup", ".sbv"}
SUBTITLE_DIRS = re.compile(r"^(?:subs?|subtitles?|subt[ií]tulos)$", re.I)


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


def build_session() -> requests.Session:
    session = requests.Session()
    retry = Retry(total=4, backoff_factor=1.0, status_forcelist=[429, 500, 502, 503, 504])
    session.mount("https://", HTTPAdapter(max_retries=retry))
    session.headers["User-Agent"] = "nas_media_cleanup/1.0"
    return session


def resolve_root(args) -> Path:
    if args.mount:
        root = mount_smb(args)
        if getattr(args, "subpath", None):
            root = root / args.subpath
        return root
    if not args.source:
        sys.exit("error: pass --source <path> (or --mount for SMB auto-mount)")
    root = Path(args.source).expanduser()
    state = probe_dir(root)
    if state == "missing":
        sys.exit(f"error: source folder not found: {root}")
    if state != "ok":
        sys.exit(f"error: source folder not reachable: {root}")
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


def mount_alive(path) -> bool:
    return probe_dir(path) == "ok"


def is_mount_bounded(path, timeout: float = 5) -> bool:
    """os.path.ismount stats the path, so it gets the same deadline."""
    out: list[bool] = []

    def work():
        try:
            out.append(os.path.ismount(path))
        except OSError:
            out.append(True)      # cannot even stat it: treat as a stale mount

    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(timeout)
    return out[0] if out else True


def force_unmount(mountpoint) -> None:
    for cmd in (["umount", "-f", str(mountpoint)],
                ["diskutil", "unmount", "force", str(mountpoint)]):
        try:
            if subprocess.run(cmd, capture_output=True, text=True, timeout=15).returncode == 0:
                return
        except subprocess.TimeoutExpired:
            sys.exit(f"error: unmounting the stale share timed out: {mountpoint}")
        except FileNotFoundError:
            continue


def mount_smb(args) -> Path:
    host = args.host or os.environ.get("NAS_SMB_HOST")
    share = args.share or os.environ.get("NAS_SMB_SHARE")
    user = os.environ.get("DS_VIDEO_ADMIN_USER")
    pw = os.environ.get("DS_VIDEO_ADMIN_PASS")
    missing = [n for n, v in [("--host / NAS_SMB_HOST", host), ("--share / NAS_SMB_SHARE", share),
                              ("DS_VIDEO_ADMIN_USER", user), ("DS_VIDEO_ADMIN_PASS", pw)] if not v]
    if missing:
        sys.exit("error: --mount needs these environment variables: " + ", ".join(missing))
    mountpoint = Path.home() / "mnt" / share
    if is_mount_bounded(mountpoint):
        if mount_alive(mountpoint):
            return mountpoint
        print(f"share at {mountpoint} is not responding - unmounting and remounting",
              file=sys.stderr)
        force_unmount(mountpoint)
    mountpoint.mkdir(parents=True, exist_ok=True)
    print(f"mounting //{host}/{share} -> {mountpoint}", file=sys.stderr)
    url = f"//{quote(user, safe='')}:{quote(pw, safe='')}@{host}/{quote(share, safe='')}"
    proc = subprocess.run(["mount_smbfs", url, str(mountpoint)], capture_output=True, text=True)
    if proc.returncode != 0:
        # mount_smbfs echoes the URL (with credentials) on failure - redact it first.
        detail = proc.stderr.strip().replace(quote(pw, safe=""), "****").replace(pw, "****")
        sys.exit(f"error: mount_smbfs failed (exit {proc.returncode}) for //{user}@{host}/{share}\n  {detail}")
    if not mount_alive(mountpoint):
        sys.exit(f"error: share mounted but not reachable: {mountpoint}")
    return mountpoint


# --------------------------------------------------------------------------- scan

def workdir_of(args) -> Path:
    """The dataplane working dir (created if missing) that holds the CSV/cache files."""
    d = Path(args.workdir).expanduser()
    d.mkdir(parents=True, exist_ok=True)
    return d


# Scan-only side-file names (samples, trailers, extras). Deliberately separate from
# SKIP_NAMES, which is tidy's delete rule. Matched against a whole lowercased stem
# or folder name; "extra" counts only as the entire name.
SCAN_EXTRAS = re.compile(
    r"(?:.*[-._ ])?(?:sample|smpl|trailer|featurettes?|behind[-._ ]the[-._ ]scenes|extras)(?:[-._ ].*)?|extra",
    re.I,
)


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


SCAN_DIR_DEADLINE = 120  # seconds one folder listing may take before the scan aborts
_SCAN_WATCH: dict = {"path": "", "t": 0.0}


def _scan_watchdog() -> None:
    """A dead SMB link blocks a listing in the kernel and no exception ever comes.
    This thread is independent of the walk: if one folder takes longer than the
    deadline it names the folder and ends the process (non-zero) so the scan
    never hangs; films.csv is only written after a complete walk."""
    while True:
        time.sleep(5)
        if _SCAN_WATCH["t"] and time.monotonic() - _SCAN_WATCH["t"] > SCAN_DIR_DEADLINE:
            sys.stderr.write(f"error: listing {_SCAN_WATCH['path']} did not finish in "
                             f"{SCAN_DIR_DEADLINE}s (share stalled?); scan aborted, "
                             f"films.csv not written\n")
            sys.stderr.flush()
            os._exit(2)
SCAN_TV = re.compile(r"s\d{1,2}e\d{1,3}|season[ ._-]?\d+", re.I)


def _scan_dir(path: str, skip: Path | None, out: list, extras: list) -> None:
    """Depth-first os.scandir walk. Entry types come from the directory listing,
    so there is no per-file stat (slow over SMB). Appends (dir, [video names])
    for every folder that directly holds a film video."""
    _SCAN_WATCH["path"], _SCAN_WATCH["t"] = path, time.monotonic()
    try:
        with os.scandir(path) as it:
            entries = sorted(it, key=lambda e: e.name)
    except OSError as exc:
        sys.exit(f"error: cannot list {path}: {exc}; scan aborted, films.csv not written")
    vids, subs = [], []
    for e in entries:
        if e.name.startswith("."):
            continue
        if e.is_dir(follow_symlinks=False):
            if skip and Path(e.path) == skip:
                continue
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
        _scan_dir(e.path, skip, out, extras)


def cmd_scan(args) -> None:
    t0 = time.monotonic()
    root = resolve_root(args)
    dest = Path(args.dest).expanduser().resolve() if args.dest else None
    workdir = workdir_of(args)
    out = workdir / "films.csv"
    # Carry existing parses forward by video path so enrich cache keys and
    # overrides keep matching the films already looked up.
    known: dict[str, tuple[str, str]] = {}
    for name in ("films_enriched.csv", "films.csv"):
        f = workdir / name
        if f.exists():
            for r in csv.DictReader(f.open()):
                known.setdefault(r["path"], (r["title"], r["year"]))
    folders: list = []
    extras: list = []
    threading.Thread(target=_scan_watchdog, daemon=True).start()
    _scan_dir(str(root), dest, folders, extras)
    _SCAN_WATCH["t"] = 0.0  # walk finished: stand the watchdog down
    rows, review, skipped = [], [], 0
    review += [(x, "skipped as extras/sample") for x in extras]
    for d, vids in folders:
        folder = Path(d)
        loose = folder == root or folder.parent == root  # genre/series folder level
        ft, fy = parse_name(folder.name)
        parsed = {}
        file_keys = {(t.lower(), y or "") for t, y in (parse_name(Path(v).stem) for v in vids) if t}
        multi = len(file_keys) > 1  # distinct films in one folder: do not stamp the folder title on them
        for v in vids:
            p = str(folder / v)
            if p in known:
                parsed[v] = known[p]
                continue
            title, year = parse_name(Path(v).stem)
            if not loose and ft and not multi:
                # The folder name carries the title/year; the file name fills gaps.
                if not title:
                    title, year = ft, year or fy
                elif fy and (not year or len(ft) >= len(title)):
                    title, year = ft, fy
            parsed[v] = (title, year or "")
        keys = {(t.lower(), y) for t, y in parsed.values() if t}
        if len(keys) > 1 or multi:
            review.append((d, "several distinct films in one folder"))
        if SCAN_TV.search(folder.name) or any(SCAN_TV.search(v) for v in vids):
            review.append((d, "TV season/episodes"))
        for v in vids:
            title, year = parsed[v]
            if not title:
                skipped += 1
                continue
            rows.append({"path": str(folder / v), "filename": v, "title": title, "year": year})
    # A share that is mounted but half-empty must not wipe the film list.
    prefix = str(root).rstrip("/") + "/"
    in_root = sum(1 for kp in known if kp.startswith(prefix))
    if in_root and len(rows) < in_root / 2:
        sys.exit(f"error: scan found only {len(rows)} films but {in_root} under {root} are on file; "
                 f"share looks empty or partly unreachable; films.csv not written")
    with out.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["path", "filename", "title", "year"])
        w.writeheader()
        w.writerows(rows)
    with (workdir / "scan_review.csv").open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["folder", "reason"])
        w.writerows(review)
    if extras:
        print(f"{len(extras)} sample/extras items skipped (listed in scan_review.csv)")
    print(f"scanned {len(rows)} video files in {len(folders)} folders under {root} "
          f"({skipped} unparsed) in {time.monotonic() - t0:.1f}s\nwrote {out}")
    if review:
        print(f"{len(review)} folders flagged for review -> {workdir / 'scan_review.csv'}")
        for d, why in review:
            print(f"  review: {d} ({why})")


# ------------------------------------------------------------------------- enrich

def load_cache(path: Path) -> dict:
    if path.exists():
        return json.loads(path.read_text())
    return {}


def save_cache(path: Path, cache: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cache))
    tmp.replace(path)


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


def omdb_lookup(session, apikey, title, year, cache) -> dict:
    key = f"{title.lower()}|{year or ''}"
    # A cached quota error is stale (the limit resets); retry it as a fresh miss
    # so the film is not permanently stuck as "not found".
    if key in cache and not is_quota_error(cache[key]):
        return cache[key]
    # type=movie: the title lookup must never answer with a same-named series, episode
    # or game; a miss falls through to the title search, which also takes movies only.
    params = {"apikey": apikey, "t": title, "type": "movie", "plot": "short"}
    if year:
        params["y"] = year
    data = session.get(OMDB_URL, params=params, timeout=20).json()
    if is_quota_error(data):
        raise OmdbQuotaError(data.get("Error", "quota error"))
    if data.get("Response") == "False" and year:  # retry without the year
        params.pop("y")
        data = session.get(OMDB_URL, params=params, timeout=20).json()
        if is_quota_error(data):
            raise OmdbQuotaError(data.get("Error", "quota error"))
    if data.get("Response") == "False":  # last resort: title search, best hit wins
        found = session.get(OMDB_URL, params={"apikey": apikey, "s": title}, timeout=20).json()
        if is_quota_error(found):
            raise OmdbQuotaError(found.get("Error", "quota error"))
        hit = best_search_hit(found.get("Search"), title, year)
        if hit:
            data = session.get(OMDB_URL, params={"apikey": apikey, "i": hit["imdbID"],
                                                 "plot": "short"}, timeout=20).json()
            if is_quota_error(data):
                raise OmdbQuotaError(data.get("Error", "quota error"))
    cache[key] = data
    return data


def omdb_by_id(session, apikey, imdb_id, cache) -> dict:
    """Exact OMDb lookup by IMDb id, cached under "id|tt...". Raises OmdbQuotaError."""
    key = f"id|{imdb_id}"
    if key in cache and not is_quota_error(cache[key]):
        return cache[key]
    data = session.get(OMDB_URL, params={"apikey": apikey, "i": imdb_id, "plot": "short"},
                       timeout=20).json()
    if is_quota_error(data):
        raise OmdbQuotaError(data.get("Error", "quota error"))
    cache[key] = data
    return data


# A TV episode file (S01E02) or a season folder (Season 1, S01) is not a film.
TV_FILE = re.compile(r"S\d{1,2}E\d{1,2}", re.I)
TV_FOLDER = re.compile(r"^(?:season[ ._-]*\d+|s\d{2})$", re.I)


def is_tv(path) -> bool:
    path = Path(path)
    return bool(TV_FILE.search(path.name)) or any(TV_FOLDER.match(p.name) for p in path.parents)


def load_overrides(path: Path) -> dict:
    """overrides.csv (name,title,year,imdb_id[,franchise]), keyed on a release folder
    or file name. An optional franchise column puts the film in that series when
    Wikidata does not (e.g. an animated spin-off)."""
    if not path.exists():
        return {}
    return {(r.get("name") or "").strip(): r for r in csv.DictReader(path.open())
            if (r.get("name") or "").strip()}


def extract(data: dict):
    def clean(v):
        return None if v in (None, "N/A", "") else v

    imdb = clean(data.get("imdbRating"))
    rt = None
    for r in data.get("Ratings", []):
        if r.get("Source") == "Rotten Tomatoes":
            num = re.sub(r"\D", "", r.get("Value", ""))
            rt = int(num) if num else None
    genre = clean(data.get("Genre"))
    genres = [g.strip() for g in genre.split(",")] if genre else []
    return imdb, rt, genres


# --------------------------- multi-source resolver ---------------------------
# OMDb is primary; TMDB and TVDB fill in when OMDb has no match (or when its
# quota is spent, so the cache and the other providers still get a chance).
# Every provider is normalized to the same record shape before it leaves here.
BRACKET_GROUP = re.compile(r"[\(\[\{][^)\]\}]*[\)\]\}]")
# Foreign genre vocabularies mapped onto the IMDb/OMDb names the rest of the
# pipeline expects (e.g. TMDB says "Science Fiction", IMDb says "Sci-Fi").
GENRE_MAP = {
    "science fiction": "Sci-Fi",
    "suspense": "Thriller",
    "reality": "Reality-TV",
    "talk show": "Talk-Show",
    "game show": "Game-Show",
    "film noir": "Film-Noir",
}
TMDB_URL = "https://api.themoviedb.org/3"
TVDB_URL = "https://api4.thetvdb.com/v4"
TVDB_TOKEN = ""  # one TVDB login per run, reused for every lookup
# A row that resolved to nothing: every resolver column blank, source included.
BLANK_RESULT = {"matched_title": "", "matched_year": "", "imdb_id": "", "type": "",
                "imdb_rating": "", "imdb_votes": "", "rt_rating": "", "main_genre": "",
                "genres": "", "source": ""}

# A trailing opening bracket with no closing partner (the existing BRACKET_GROUP
# only strips balanced groups, so e.g. "['1080p" would survive it).
TRAILING_OPEN_BRACKET = re.compile(r"\s*[\(\[\{][^)\]\}]*$")
# A distributor prefix some releases carry before the film's own title.
DISTRIBUTOR_PREFIX = re.compile(r"^\s*disney presents\b[\s:\-–—]*", re.I)
# A trailing release qualifier that is not the film's title.
TRAILING_VERSION = re.compile(r"\s*\b(?:colorized|special|anniversary) version\b\s*$", re.I)


def clean_title(title: str) -> str:
    """Title with (...) / [...] / {...} groups and stray release tags stripped.

    Falls back to the original when cleaning would leave nothing usable.
    """
    cleaned = TRAILING_OPEN_BRACKET.sub(" ", title)
    cleaned = BRACKET_GROUP.sub(" ", cleaned)
    cleaned = DISTRIBUTOR_PREFIX.sub("", cleaned)
    cleaned = TRAILING_VERSION.sub("", cleaned)
    cleaned = JUNK.sub(" ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -–—_.:[](){}")
    return cleaned or title


def reconcile_genres(names) -> list[str]:
    """Map provider genre names onto the IMDb vocab; keep order, drop repeats."""
    out = []
    for name in names:
        name = (name or "").strip()
        if not name:
            continue
        mapped = GENRE_MAP.get(name.lower(), name)
        if mapped not in out:
            out.append(mapped)
    return out


# Most specific genre first. A film with several genres goes to the highest-ranked
# one it has, whatever order its source lists them in; genres not listed here
# rank after every listed one. Superhero is a separate flag, not part of the rank.
GENRE_RANK = ["Sci-Fi", "Horror", "Fantasy", "Western", "War", "Musical", "Animation",
              "Documentary", "Sport", "Biography", "History", "Mystery", "Romance",
              "Crime", "Thriller", "Family", "Comedy", "Adventure", "Drama", "Action"]


def genre_rank(genre: str) -> int:
    return GENRE_RANK.index(genre) if genre in GENRE_RANK else len(GENRE_RANK)


def split_genres(text: str) -> list[str]:
    return [g.strip() for g in (text or "").split(",") if g.strip()]


def pick_genre(genres) -> str:
    """The most specific genre of the list ('' when empty); ties keep list order."""
    genres = [g for g in genres if g]
    return min(genres, key=genre_rank) if genres else ""


def make_record(source, title="", year="", imdb_id="", type_="",
                imdb_rating="", imdb_votes="", rt_rating="", genres=()) -> dict:
    """A normalized lookup record; every value is a string ('' when unknown)."""
    genres = reconcile_genres(genres)
    return {
        "source": source,
        "matched_title": title or "",
        "matched_year": str(year or ""),
        "imdb_id": imdb_id or "",
        "type": type_ or "",
        "imdb_rating": "" if imdb_rating is None else imdb_rating,
        "imdb_votes": imdb_votes or "",
        "rt_rating": "" if rt_rating is None else rt_rating,
        "main_genre": pick_genre(genres),
        "genres": ", ".join(genres),
    }


def omdb_record(data: dict) -> dict:
    """Normalize a positive OMDb response into the shared record shape."""
    imdb, rt, genres = extract(data)
    return make_record("omdb", data.get("Title", ""), data.get("Year", ""),
                       data.get("imdbID", ""), data.get("Type", ""), imdb,
                       data.get("imdbVotes", ""), rt, genres)


def _json_ok(resp) -> dict:
    """The JSON body of a successful response; anything else raises RequestException."""
    resp.raise_for_status()
    try:
        data = resp.json()
    except ValueError as exc:
        raise requests.RequestException(f"invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise requests.RequestException("unexpected response payload")
    return data


def tmdb_lookup(session, key, title, year, cache) -> dict | None:
    """Resolve a film via TMDB (search -> details), caching the raw JSON.

    A failed request (HTTP error, bad key, error payload) raises and caches
    nothing; only a successful search with no plausible hit caches {}.
    """
    ckey = f"{title.lower()}|{year or ''}"
    if ckey not in cache:
        params = {"api_key": key, "query": title}
        if year:
            params["year"] = year
        found = _json_ok(session.get(f"{TMDB_URL}/search/movie", params=params, timeout=20))
        if found.get("success") is False or "status_code" in found:
            raise requests.RequestException(f"tmdb error: {found.get('status_message', '')}")
        hits = [{"Title": h.get("title") or h.get("original_title") or "",
                 "Year": (h.get("release_date") or "")[:4],
                 "Type": "movie", "_src": h} for h in found.get("results") or []]
        best = best_search_hit(hits, title, year)
        if best is None:
            cache[ckey] = {}
        else:
            detail = _json_ok(session.get(
                f"{TMDB_URL}/movie/{best['_src']['id']}",
                params={"api_key": key, "append_to_response": "external_ids"},
                timeout=20))
            if detail.get("success") is False or "status_code" in detail:
                raise requests.RequestException(f"tmdb error: {detail.get('status_message', '')}")
            cache[ckey] = detail
    raw = cache[ckey]
    if not raw:
        return None
    return make_record("tmdb", raw.get("title") or raw.get("original_title") or "",
                       (raw.get("release_date") or "")[:4],
                       (raw.get("external_ids") or {}).get("imdb_id") or "", "movie",
                       "", "", "", [g.get("name", "") for g in raw.get("genres") or []])


def tvdb_token(session, key) -> str:
    """Log in once per run and reuse the returned JWT for every TVDB call.

    A failed login or an empty token raises; it is never a not-found.
    """
    global TVDB_TOKEN
    if not TVDB_TOKEN:
        resp = _json_ok(session.post(f"{TVDB_URL}/login", json={"apikey": key}, timeout=20))
        token = (resp.get("data") or {}).get("token") or ""
        if not token:
            raise requests.RequestException("tvdb login failed: no token")
        TVDB_TOKEN = token
    return TVDB_TOKEN


def tvdb_imdb_id(raw: dict) -> str:
    """The IMDb id TVDB carries, if any (direct field or among its remote ids)."""
    if raw.get("imdbId"):
        return raw["imdbId"]
    for r in raw.get("remoteIds") or []:
        if str(r.get("sourceName", "")).lower().startswith("imdb"):
            return r.get("id") or ""
    return ""


def tvdb_lookup(session, key, title, year, cache) -> dict | None:
    """Resolve a film via TVDB (search -> extended), caching the raw JSON.

    A failed request raises and caches nothing (see tmdb_lookup).
    """
    ckey = f"{title.lower()}|{year or ''}"
    if ckey not in cache:
        headers = {"Authorization": f"Bearer {tvdb_token(session, key)}"}
        params = {"query": title, "type": "movie"}
        if year:
            params["year"] = year
        found = _json_ok(session.get(f"{TVDB_URL}/search", params=params,
                                     headers=headers, timeout=20))
        hits = [{"Title": h.get("name") or "", "Year": str(h.get("year") or ""),
                 "Type": "movie", "_src": h} for h in (found.get("data") or [])
                if (h.get("type") or "").lower() == "movie"]
        best = best_search_hit(hits, title, year)
        if best is None:
            cache[ckey] = {}
        else:
            src = best["_src"]
            mid = src.get("tvdb_id") or src.get("id")
            detail = _json_ok(session.get(f"{TVDB_URL}/movies/{mid}/extended",
                                          headers=headers, timeout=20))
            cache[ckey] = detail.get("data") or {}
    raw = cache[ckey]
    if not raw:
        return None
    return make_record("tvdb", raw.get("name", ""), raw.get("year", ""), tvdb_imdb_id(raw),
                       "movie", "", "", "",
                       [g.get("name", "") for g in raw.get("genres") or []])


def cmd_enrich(args) -> None:
    global TVDB_TOKEN
    workdir = workdir_of(args)
    films = list(csv.DictReader((workdir / "films.csv").open()))
    apikey = args.apikey or os.environ.get("OMDB_API_KEY")
    if not apikey:
        sys.exit("error: set $OMDB_API_KEY (secret-set OMDB_API_KEY) or pass --apikey")
    omdb_path, tmdb_path, tvdb_path = (workdir / "omdb_cache.json",
                                       workdir / "tmdb_cache.json",
                                       workdir / "tvdb_cache.json")
    omdb_cache, tmdb_cache, tvdb_cache = (load_cache(omdb_path), load_cache(tmdb_path),
                                          load_cache(tvdb_path))
    TVDB_TOKEN = ""  # one login per run
    session = build_session()
    out_rows, lookups = [], 0
    quota_stopped = False
    overrides = load_overrides(workdir / "overrides.csv")
    # The franchise/superhero tags come from the `franchise` step, not from here:
    # carry them over by path so a re-enrich does not wipe them.
    prior_tags = {}
    enriched_path = workdir / "films_enriched.csv"
    if enriched_path.exists():
        prior_tags = {r["path"]: r for r in csv.DictReader(enriched_path.open())}

    def by_id(imdb_id):
        """(OMDb record or None, blocked) for an IMDb id; counts against --max-lookups."""
        nonlocal lookups, quota_stopped
        ckey = f"id|{imdb_id}"
        cached = ckey in omdb_cache and not is_quota_error(omdb_cache[ckey])
        if not cached and (quota_stopped or lookups >= args.max_lookups):
            return None, True
        try:
            data = omdb_by_id(session, apikey, imdb_id, omdb_cache)
        except OmdbQuotaError as exc:
            print(f"  quota reached ({exc}); no further OMDb lookups this run", file=sys.stderr)
            quota_stopped = True
            return None, True
        except requests.RequestException as exc:
            print(f"  omdb id lookup failed: {exc}", file=sys.stderr)
            return None, False
        if not cached:
            lookups += 1
            save_cache(omdb_path, omdb_cache)
            time.sleep(args.sleep)
        return (omdb_record(data) if data.get("Response") != "False" else None), False

    for i, row in enumerate(films, 1):
        prior = prior_tags.get(row["path"], {})
        row["franchise"], row["superhero"] = prior.get("franchise", ""), prior.get("superhero", "")
        if is_tv(row["path"]):
            row.update(BLANK_RESULT)
            row["status"] = "tv"      # episodes are not films: no lookups, never moved
            out_rows.append(row)
            continue
        ov = (overrides.get(Path(row["path"]).parent.name) or overrides.get(row["filename"]) or {})
        title, year = (ov.get("title") or row["title"]), (ov.get("year") or row["year"])
        result, omdb_blocked, error = None, False, ""
        fallback = None  # first record seen (ladder order), kept when none has a genre
        if (ov.get("imdb_id") or "").strip():
            rec, omdb_blocked = by_id(ov["imdb_id"].strip())
            if rec and rec["main_genre"]:
                result = rec
            elif rec:
                fallback = rec
        # Ladder 1-2: OMDb exact, then the cleaned title.
        tried = [title]
        cleaned = clean_title(title)
        if cleaned and cleaned != title:
            tried.append(cleaned)
        for t in tried:
            if result is not None:
                break
            # A cached quota error is a miss, matching omdb_lookup's own rule - so
            # the retry counts against the cap and its fresh result is persisted.
            ckey = f"{t.lower()}|{year}"
            cached = ckey in omdb_cache and not is_quota_error(omdb_cache[ckey])
            # Quota/limit spent: keep using the cache, skip only fresh web calls.
            if not cached and (quota_stopped or lookups >= args.max_lookups):
                omdb_blocked = True
                continue
            try:
                data = omdb_lookup(session, apikey, t, year, omdb_cache)
            except OmdbQuotaError as exc:
                print(f"  quota reached ({exc}); no further OMDb lookups this run",
                      file=sys.stderr)
                quota_stopped = True
                omdb_blocked = True
                continue
            except requests.RequestException as exc:
                error = str(exc)
                break
            if not cached:
                lookups += 1
                save_cache(omdb_path, omdb_cache)
                time.sleep(args.sleep)
            if data.get("Response") != "False":
                rec = omdb_record(data)
                if rec["main_genre"]:
                    result = rec
                elif fallback is None:
                    fallback = rec
        # Ladder 3-4: TMDB then TVDB, each only when its key is present.
        if result is None and not error:
            if args.tmdb_key:
                ckey = f"{title.lower()}|{year}"
                fresh = ckey not in tmdb_cache
                try:
                    rec = tmdb_lookup(session, args.tmdb_key, title, year, tmdb_cache)
                except requests.RequestException as exc:
                    print(f"  tmdb lookup failed: {exc}", file=sys.stderr)
                    rec = None
                if fresh:
                    save_cache(tmdb_path, tmdb_cache)
                if rec and rec["main_genre"]:
                    result = rec
                elif rec and fallback is None:
                    fallback = rec
            if result is None and args.tvdb_key:
                ckey = f"{title.lower()}|{year}"
                fresh = ckey not in tvdb_cache
                try:
                    rec = tvdb_lookup(session, args.tvdb_key, title, year, tvdb_cache)
                except requests.RequestException as exc:
                    print(f"  tvdb lookup failed: {exc}", file=sys.stderr)
                    rec = None
                if fresh:
                    save_cache(tvdb_path, tvdb_cache)
                if rec and rec["main_genre"]:
                    result = rec
                elif rec and fallback is None:
                    fallback = rec
        # A TMDB/TVDB match carries no OMDb ratings and its genres can be wrong: look
        # the film up on OMDb by its IMDb id. On a quota hit it keeps its record and
        # is retried next run.
        if result and result.get("imdb_id") and result["source"] != "omdb":
            rec, _ = by_id(result["imdb_id"])
            if rec and rec["main_genre"]:
                result = rec
        # TVDB carries no rating; keep the OMDb rung's rating and votes when the
        # record that supplies the genre lacks them, so a low-rated film is still
        # scored for the purge. The genre-less OMDb stubs carry no rating, so
        # nothing is borrowed from a wrong match.
        if result and fallback:
            for field in ("imdb_rating", "imdb_votes", "rt_rating"):
                if not result.get(field) and fallback.get(field):
                    result[field] = fallback[field]
        row.update(BLANK_RESULT)
        if error:
            row["status"] = f"error: {error}"
        elif result:
            row.update(result)
            row["status"] = "matched"
        elif fallback:
            # Resolved the film but no provider knew a genre: leave it visible and
            # out of classification rather than calling it matched.
            row.update(fallback)
            row["status"] = "no_genre"
        elif omdb_blocked:
            # OMDb was quota-blocked and nothing else resolved: retry later.
            row["status"] = "deferred"
        else:
            row["status"] = "not_found"
        out_rows.append(row)
        if i % 25 == 0:
            print(f"  {i}/{len(films)} ({lookups} new OMDb lookups this run)", file=sys.stderr)
    fields = ["path", "filename", "title", "year", "status", "matched_title", "matched_year",
              "imdb_id", "type", "imdb_rating", "imdb_votes", "rt_rating", "main_genre", "genres",
              "source", "franchise", "superhero"]
    out = workdir / "films_enriched.csv"
    with out.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        w.writerows(out_rows)
    matched = sum(1 for r in out_rows if r["status"] == "matched")
    print(f"{matched}/{len(out_rows)} matched, {lookups} new OMDb lookups this run\nwrote {out}")


# ------------------------------------------------------------------------- report

# The purge list lives in this repo, as Markdown the operator edits: a film whose
# line is deleted is kept. Each line ends with the film's path in backticks,
# relative to the root named in the header; purge reads only those paths.
PURGE_LIST = Path(__file__).resolve().parent / "purge.md"
PURGE_ROOT = re.compile(r"^Paths are relative to `([^`]+)`")
PURGE_ITEM = re.compile(r"^\s*[-*+]\s.*`([^`]+)`\s*$")


def home_short(p: Path) -> str:
    """p with the home folder written as ~ (keeps the user's name out of the list)."""
    try:
        return "~/" + str(p.relative_to(Path.home()))
    except ValueError:
        return str(p)


def write_purge_list(path: Path, rows: list[dict], root: Path) -> None:
    """Write the drop candidates as an editable Markdown list grouped by genre."""
    by_genre: dict[str, list[dict]] = {}
    for r in rows:
        by_genre.setdefault(r.get("main_genre") or "Other", []).append(r)
    lines = ["# Purge list", "",
             "Films `purge` will permanently delete. **Delete a line to keep that film.**",
             "Re-running `report` rewrites this file: commit your edits first, then",
             "`git diff` shows any film that came back.", "",
             f"Paths are relative to `{home_short(root)}`.", "",
             "Run `uv run nas_media_cleanup.py purge --source <root>` (dry run), then add `--apply`.",
             "", f"{len(rows)} films.", ""]
    for genre in sorted(by_genre):
        films = sorted(by_genre[genre], key=lambda r: ((r.get("matched_title") or r["title"]).lower(),
                                                       r.get("matched_year") or ""))
        lines += [f"## {genre} ({len(films)})", ""]
        for r in films:
            rt = f"{r['rt_rating']}%" if r.get("rt_rating") else "-"
            rel = Path(r["path"]).relative_to(root)
            lines.append(f"- {r.get('matched_title') or r['title']} ({r.get('matched_year') or r['year']})"
                         f" — IMDb {r.get('imdb_rating') or '-'}, RT {rt} — `{rel}`")
        lines.append("")
    path.write_text("\n".join(lines))


def read_purge_list(path: Path) -> tuple[Path | None, list[str]]:
    """(root from the header, relative paths of the films still listed)."""
    root, rels = None, []
    for line in path.read_text().splitlines():
        if m := PURGE_ROOT.match(line):
            root = Path(m.group(1)).expanduser()
        elif m := PURGE_ITEM.match(line):
            rels.append(m.group(1))
    return root, rels


def rewrite_purge_list(path: Path, src: str, dest: str) -> None:
    """Point purge.md at a moved item, as rewrite_paths does for the CSVs."""
    if not path.exists():
        return
    root, _ = read_purge_list(path)
    if root is None:
        return
    try:
        rs, rd = str(Path(src).relative_to(root)), str(Path(dest).relative_to(root))
    except ValueError:
        return
    text = path.read_text()
    new = text.replace(f"`{rs}`", f"`{rd}`").replace(f"`{rs}/", f"`{rd}/")
    if new != text:
        path.write_text(new)


# IMDb at or above this keeps a film whatever its Rotten Tomatoes score.
IMDB_KEEP = 7.0


def is_low(imdb: str, rt: str) -> bool:
    try:
        if imdb and float(imdb) >= IMDB_KEEP:
            return False
        if imdb and float(imdb) <= 5.0:
            return True
    except ValueError:
        pass
    try:
        if rt and int(rt) < 60:
            return True
    except ValueError:
        pass
    return False


# A film that belongs to a trilogy, box set or franchise is held back from the
# drop list: one weak entry should not break up the set.
COLLECTION_WORDS = re.compile(
    r"\b(trilogy|quadrilogy|anthology|collection|box ?set|complete|saga|franchise|omnibus)\b", re.I)
TRAILING_SEQ = re.compile(r"\s+(?:part\s*)?(?:[ivxlcdm]+|\d+)\s*$", re.I)


def title_stem(title: str) -> str:
    """Lower-cased base title with any ':'-subtitle and sequel marker removed."""
    t = title.lower().strip().split(":", 1)[0]
    t = TRAILING_SEQ.sub("", t)
    return re.sub(r"\s+", " ", t).strip(" -:.,&'")


def find_collections(rows: list[dict]) -> dict[str, str]:
    """Map each film path to its collection name ('' when it stands alone).

    A film is grouped when its folder holds several videos (a box set), its
    folder is named like a collection, its title stem is shared by two or more
    films (numbered sequels such as "Toy Story 2"), or Wikidata places it in a
    collection/franchise (so a deliberately-kept set is never split by a drop).
    Every superhero film is grouped too, so the purge never drops one.
    """
    if not rows:
        return {}
    root = Path(os.path.commonpath([r["path"] for r in rows]))
    per_dir: dict[Path, int] = {}
    for r in rows:
        d = Path(r["path"]).parent
        per_dir[d] = per_dir.get(d, 0) + 1
    stems: dict[str, list[str]] = {}
    for r in rows:
        if r["status"] == "matched":
            stems.setdefault(title_stem(r["matched_title"] or r["title"]), []).append(r["path"])
    series = {s for s, paths in stems.items() if s and len(paths) >= 2}
    out = {}
    for r in rows:
        folder = Path(r["path"]).parent
        if folder.parent != root and per_dir.get(folder, 0) >= 2:
            label = folder.name                      # folder holding several films
        elif COLLECTION_WORDS.search(folder.name):
            label = folder.name                      # folder named like a collection
        else:
            stem = title_stem(r["matched_title"] or r["title"])
            label = stem.title() if stem in series else ""
            if not label:
                # Any Wikidata franchise is kept whole, even a lone member.
                label = (r.get("franchise") or "").strip()
            if not label and (r.get("superhero") or "").strip() == "1":
                # Superhero films sit in loose, obscure shared universes, so
                # every one is kept, tagged series or not.
                label = "Superhero"
        out[r["path"]] = label
    return out


def write_csv(path: Path, rows: list[dict], fields: list[str]) -> None:
    with path.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)


def cmd_report(args) -> None:
    workdir = workdir_of(args)
    rows = list(csv.DictReader((workdir / "films_enriched.csv").open()))
    collections = find_collections(rows)
    fields = list(rows[0].keys()) + ["collection"]
    low = [r for r in rows if r["status"] == "matched" and is_low(r["imdb_rating"], r["rt_rating"])]
    for r in low:
        r["collection"] = collections.get(r["path"], "")
    # Members of a trilogy/box set are not counted as drop candidates.
    drop = [r for r in low if not r["collection"]]
    held = [r for r in low if r["collection"]]
    write_csv(workdir / "low_rated.csv", drop, fields)
    write_csv(workdir / "low_rated_collections.csv", held, fields)
    root = Path(os.path.commonpath([r["path"] for r in rows]))
    write_purge_list(PURGE_LIST, drop, root)
    unmatched = [r for r in rows if r["status"] == "not_found"]
    # A provider matched the film but had no genre for it, so it stays in _Unknown/.
    # Surface it here too, or a resolved-but-genre-less film is invisible everywhere.
    no_genre = [r for r in rows if r["status"] == "no_genre"]
    print(f"{len(drop)} low-rated films to review (IMDb <= 5 or RT < 60%, unless IMDb >= 7) -> {PURGE_LIST}")
    print(f"{len(held)} low-rated films held back as part of a collection "
          f"-> {workdir / 'low_rated_collections.csv'}")
    print(f"{len(unmatched)} films not found on OMDb, {len(no_genre)} matched without a genre")
    if (unmatched or no_genre) and args.list_unmatched:
        for r in unmatched + no_genre:
            print(f"  ? {r['filename']}")


def cmd_summary(args) -> None:
    workdir = workdir_of(args)
    rows = list(csv.DictReader((workdir / "films_enriched.csv").open()))
    counts: dict[str, int] = {}
    for r in rows:
        if r["status"] == "matched":
            counts[r["main_genre"] or "(none)"] = counts.get(r["main_genre"] or "(none)", 0) + 1
    for genre, n in sorted(counts.items(), key=lambda kv: -kv[1]):
        print(f"{n:5d}  {genre}")


# ---------------------------------------------------------------------- franchise

# Wikidata film franchises (P179 "part of the series") and the superhero
# genre (P136), keyed on the IMDb id (P345) every row already carries. No API
# key is needed. A series only counts as a franchise when its "instance of"
# (P31) is one of these types; the tier ranks which series wins when a film
# belongs to several (an umbrella shared universe beats a plain series, which
# beats a multi-film set). A film is superhero when its own genre is superhero
# film OR the series it belongs to carries that genre (so a Sony's Spider-Man
# Universe entry like Kraven the Hunter, superhero only on the series, lands
# in Superhero/ too).
#
# That genre alone, though, misses a large slice of the Marvel and DC
# catalogues (DC's animated films, Joker, The Invincible Iron Man, some MCU
# titles) and Wikidata sets no publisher reliably. Every Marvel/DC film is
# wanted in Superhero/, and the studio shows up either on the film's production
# company (P272, "Marvel Studios", "DC Comics") or in the name of the series it
# belongs to ("DC Animated Movie Universe", "Sony's Spider-Man Universe",
# "Batman in film") or its own title (a solo film like Joker). Either name wins.
WIKIDATA_URL = "https://query.wikidata.org/sparql"
WIKIDATA_BATCH = 100                      # IMDb ids per SPARQL request
SUPERHERO_QID = "Q1535153"                # genre "superhero film"
FRANCHISE_TIERS = {
    "shared universe": 0, "media franchise": 0, "film franchise": 0, "franchise": 0,
    "film series": 1, "animated series": 1,
    "film trilogy": 2, "trilogy": 2, "quadrilogy": 2, "tetralogy": 2,
    "pentalogy": 2, "hexalogy": 2, "heptalogy": 2, "duology": 2, "film duology": 2,
}
QID_RE = re.compile(r"^Q\d+$")
TRAILING_COLLECTION = re.compile(r"\s+collection$", re.I)
# Marvel/DC studio names, matched against a film's production company (P272).
# "Marvel Productions" (the Transformers animation studio) is deliberately not
# one of them.
MARVEL_DC_STUDIO = re.compile(
    r"^(?:marvel (?:studios|entertainment|animation|comics)|"
    r"dc (?:comics|entertainment|studios|films))$", re.I)
# Comic-book hero names, matched against the film's title or a series it belongs
# to. Mostly Marvel/DC, but the rule is "a comic-book character", so other
# publishers' heroes are listed too (Judge Dredd/2000 AD, Hellboy/Dark Horse).
COMIC_HERO_NAME = re.compile(
    r"\bmarvel\b|(?:^|\W)dc(?:\W|$)|batman|superman|spider[- ]?man|spider[- ]?verse|"
    r"x-men|avengers|justice league|wonder woman|teen titans|iron man|"
    r"captain america|captain marvel|guardians of the galaxy|fantastic four|"
    r"black panther|ant-man|doctor strange|black widow|deadpool|wolverine|"
    r"shazam|aquaman|suicide squad|watchmen|green lantern|harley quinn|constantine|\bjoker\b|"
    r"\bdredd\b|\bhellboy\b",
    re.I)
# Wikidata's "superhero film" genre is wrong on a handful of films; these are
# re-homed into their real genre instead of Superhero/.
NOT_SUPERHERO = {
    "tt0133093", "tt0234215", "tt0242653", "tt10838180",   # The Matrix series
    "tt1663662",                                            # Pacific Rim
    "tt0822847",                                            # Priest
    "tt1464540",                                            # I Am Number Four
}
WIKIDATA_QUERY = """SELECT ?imdb ?seriesLabel ?typeLabel ?prodLabel ?hero WHERE {
  VALUES ?imdb { %s }
  ?film wdt:P345 ?imdb .
  OPTIONAL { ?film wdt:P179 ?series . OPTIONAL { ?series wdt:P31 ?type . } }
  OPTIONAL { ?film wdt:P272 ?prod . }
  OPTIONAL {
    { ?film wdt:P136 wd:%s } UNION { ?film wdt:P179 ?hseries . ?hseries wdt:P136 wd:%s }
    BIND("1" AS ?hero)
  }
  SERVICE wikibase:label { bd:serviceParam wikibase:language "en". }
}"""


def fetch_franchises(session, imdb_ids, cache) -> None:
    """Fill `cache[imdb_id]` for every id not already cached.

    One SPARQL request per batch of ids. Each entry is
    {"series": {name: [type, ...]}, "prod": [name, ...], "hero": bool}; a
    queried id with nothing found is cached as an empty entry so it is not
    retried. Raises requests.RequestException on a transport, HTTP or payload
    error, and then leaves `cache` untouched (no partial batches).
    """
    todo = [i for i in imdb_ids if i not in cache]
    new: dict = {}          # merged into `cache` only once every batch succeeded
    for start in range(0, len(todo), WIKIDATA_BATCH):
        batch = todo[start:start + WIKIDATA_BATCH]
        query = WIKIDATA_QUERY % (" ".join('"%s"' % i for i in batch),
                                  SUPERHERO_QID, SUPERHERO_QID)
        resp = session.get(WIKIDATA_URL, params={"query": query, "format": "json"},
                           timeout=60)
        resp.raise_for_status()
        try:
            data = resp.json()
        except ValueError as exc:
            raise requests.RequestException(f"wikidata: invalid JSON: {exc}") from exc
        if not isinstance((data.get("results") or {}).get("bindings"), list):
            raise requests.RequestException("wikidata: response has no results.bindings")
        for i in batch:                       # default: queried, nothing found
            new.setdefault(i, {"series": {}, "prod": [], "hero": False})
        for b in data.get("results", {}).get("bindings", []):
            entry = new.setdefault(b["imdb"]["value"],
                                     {"series": {}, "prod": [], "hero": False})
            if b.get("hero", {}).get("value") == "1":
                entry["hero"] = True
            name = b.get("seriesLabel", {}).get("value")
            if name and not QID_RE.match(name):   # skip a missing English label
                types = entry["series"].setdefault(name, [])
                t = b.get("typeLabel", {}).get("value")
                if t and t not in types:
                    types.append(t)
            studio = b.get("prodLabel", {}).get("value")
            if studio and not QID_RE.match(studio) and studio not in entry["prod"]:
                entry["prod"].append(studio)
        time.sleep(0.2)
    for k, v in new.items():
        cache.setdefault(k, v)


def franchise_of(entry: dict, title: str = "") -> tuple[str, str]:
    """(franchise, superhero) for one cached entry; '' when absent.

    The franchise is the film's series whose type ranks best in
    FRANCHISE_TIERS (ties broken by the shorter, then alphabetically earlier,
    name). A series whose type is not a recognised franchise type is ignored,
    so a list article or a "portrayed in film" topic never becomes one.
    Superhero is true when Wikidata tags the film (or its series) with the
    superhero genre, when a Marvel/DC studio produced it, or when its title or
    a series name is a known comic-book hero name (any publisher).
    """
    best = None
    for name, types in (entry.get("series") or {}).items():
        tier = min((FRANCHISE_TIERS.get((t or "").lower(), 99) for t in types),
                   default=99)
        if tier > 2:
            continue
        key = (tier, len(name), name.lower())
        if best is None or key < best[0]:
            best = (key, name)
    franchise = TRAILING_COLLECTION.sub("", best[1]).strip() if best else ""
    hero = (entry.get("hero")
            or any(COMIC_HERO_NAME.search(n) for n in (entry.get("series") or {}))
            or any(MARVEL_DC_STUDIO.match(p) for p in (entry.get("prod") or []))
            or bool(COMIC_HERO_NAME.search(title or "")))
    return franchise, ("1" if hero else "")


def cmd_franchise(args) -> None:
    workdir = workdir_of(args)
    path = workdir / "films_enriched.csv"
    rows = list(csv.DictReader(path.open()))
    if not rows:
        sys.exit("error: films_enriched.csv is empty - run scan/enrich first")
    fields = list(rows[0].keys())
    for col in ("franchise", "superhero"):
        if col not in fields:
            fields.append(col)
    overrides = load_overrides(workdir / "overrides.csv")
    cache_path = workdir / "wikidata_franchise_cache.json"
    cache = load_cache(cache_path)
    session = build_session()
    imdb_ids = [(r.get("imdb_id") or "").strip() for r in rows]
    imdb_ids = [i for i in imdb_ids if i]
    try:
        fetch_franchises(session, imdb_ids, cache)
    except requests.RequestException as exc:
        sys.exit(f"error: wikidata lookup failed: {exc}\n"
                 "  nothing written; rerun when Wikidata is reachable")
    save_cache(cache_path, cache)
    with_franchise = superheroes = 0
    for row in rows:
        row.pop("franchise", None)
        row.pop("superhero", None)
        imdb = (row.get("imdb_id") or "").strip()
        entry = cache.get(imdb, {})
        row["franchise"], row["superhero"] = franchise_of(
            entry, row.get("matched_title") or row.get("title") or "")
        if imdb in NOT_SUPERHERO:     # Wikidata mis-tags these; keep them out
            row["superhero"] = ""
        ov = (overrides.get(Path(row["path"]).parent.name)
              or overrides.get(row.get("filename", "")) or {})
        if (ov.get("franchise") or "").strip():
            row["franchise"] = ov["franchise"].strip()
        if row["franchise"]:
            with_franchise += 1
        if row["superhero"]:
            superheroes += 1
    write_csv(path, rows, fields)
    print(f"{len(rows)} films, {with_franchise} with a franchise, {superheroes} superhero, "
          f"{len(imdb_ids)} with an IMDb id\nwrote {path}")


# --------------------------------------------------------------------------- move

SERIES_ALIAS = {
    "star wars anthology": "Star Wars",
    "bourne franchise": "Bourne",
    "peter jackson's middle-earth film series": "Middle-earth",
    "batman in film": "Batman",
    "teenage mutant ninja turtles in film": "Teenage Mutant Ninja Turtles",
    "the matrix series": "The Matrix",
    "three flavours cornetto trilogy": "Cornetto Trilogy",
    "the divergent series": "Divergent",
}
# Series whose members' genre vote lands somewhere odd (e.g. most Star Wars
# films list "Action, Adventure, Fantasy"); the series goes here instead.
SERIES_GENRE = {
    "Star Wars": "Sci-Fi",
    "Dune": "Sci-Fi",
    "Hercule Poirot": "Mystery",
    "Home Alone": "Comedy",
    "Bourne": "Thriller",
    "Cornetto Trilogy": "Comedy",
}
SERIES_SUFFIX = re.compile(r"\s+(?:film series|series|franchise|trilogy|collection)$", re.I)


def clean_series(name: str) -> str:
    """Folder-friendly series name: alias first, then a trailing ' series'-style word."""
    name = (name or "").strip()
    key = re.sub(r"[‘’`]", "'", name).lower()
    if key in SERIES_ALIAS:
        return SERIES_ALIAS[key]
    stem = SERIES_SUFFIX.sub("", name).strip()
    return stem or name


def safe_name(name: str) -> str:
    name = re.sub(r"[^\w\- ]+", "", name.replace("&", " and "))
    return re.sub(r"\s+", " ", name).strip() or "_Unknown"


def wrap_name(video: Path) -> str:
    """Folder name for a loose file: its stem, dots and underscores read as spaces."""
    return safe_name(re.sub(r"[._]+", " ", video.stem))


def index_rows(rows: list[dict]):
    """(rows per folder, folders that have a film row somewhere deeper beneath them)."""
    by_folder: dict[Path, list[dict]] = {}
    nested: set[Path] = set()
    for r in rows:
        folder = Path(r["path"]).parent
        by_folder.setdefault(folder, []).append(r)
        nested.update(list(folder.parents))
    return by_folder, nested


def unit_of(video: Path, root: Path, rows_by_folder: dict, nested: set) -> Path:
    """What moves (or is deleted) with this film: its release folder, else the file.

    The folder is the unit only when it is at least two levels below root (a genre
    or series folder is never a film), holds no other film (or only rows sharing one
    IMDb id, i.e. one film split into files) and has no film row deeper beneath it.
    """
    folder = video.parent
    if folder == root or folder.parent == root:
        return video
    if folder in nested:
        return video
    ids = {(r.get("imdb_id") or "").strip() or r["path"] for r in rows_by_folder.get(folder, [])}
    if len(ids) > 1:
        return video
    return folder


def rewrite_paths(csv_path: Path, src: str, dest: str) -> None:
    """Point rows at a moved item: whole path components only (Alien is not Aliens)."""
    if not csv_path.exists():
        return
    with csv_path.open(newline="") as fh:
        reader = csv.DictReader(fh)
        fields = reader.fieldnames or []
        rows = list(reader)
    changed = False
    for r in rows:
        p = r.get("path") or ""
        if p == src:
            r["path"], changed = dest, True
        elif p.startswith(src + "/"):
            r["path"], changed = dest + p[len(src):], True
    if not changed:
        return
    tmp = csv_path.with_name(csv_path.name + ".tmp")
    write_csv(tmp, rows, fields)
    tmp.replace(csv_path)


def series_genres(rows: list[dict]) -> dict[str, str]:
    """Series name -> the one genre all its members share; only series of 2+ films.

    Counts distinct non-superhero films (by IMDb id, else path). The genre is the
    members' most common picked genre; a tie goes to the more specific genre.
    SERIES_GENRE pins the genre for a series whose vote lands somewhere odd.
    """
    films: dict[str, dict[str, str]] = {}
    for r in rows:
        series = clean_series(r.get("franchise") or "")
        if not series or (r.get("superhero") or "").strip() == "1" or is_tv(r["path"]):
            continue
        films.setdefault(series, {})[(r.get("imdb_id") or "").strip() or r["path"]] = row_genre(r)
    out = {}
    for series, members in films.items():
        if len(members) < 2:
            continue
        counts: dict[str, int] = {}
        for g in members.values():
            if g:
                counts[g] = counts.get(g, 0) + 1
        out[series] = min(counts, key=lambda g: (-counts[g], genre_rank(g))) if counts else ""
        out[series] = SERIES_GENRE.get(series, out[series])
    return out


def row_genre(r: dict) -> str:
    """The folder genre of one row ('' when unresolved): most specific of its genres."""
    if r.get("status") != "matched":
        return ""
    return pick_genre(split_genres(r.get("genres", ""))) or r.get("main_genre", "")


def cmd_move(args) -> None:
    workdir = workdir_of(args)
    rows = list(csv.DictReader((workdir / "films_enriched.csv").open()))
    if not rows:
        sys.exit("error: films_enriched.csv is empty - run scan/enrich first")
    missing = [c for c in ("franchise", "superhero") if c not in rows[0]]
    if missing:
        sys.exit(f"error: films_enriched.csv has no {missing} column - run franchise first")
    root = (Path(args.source).expanduser() if args.source
            else Path(os.path.commonpath([r["path"] for r in rows])))
    dest_root = Path(args.dest).expanduser()
    series_genre = series_genres(rows)
    by_folder, nested = index_rows(rows)
    franchise_names = set()
    for r in rows:
        fr = (r.get("franchise") or "").strip()
        if fr:
            franchise_names.update({fr.lower(), clean_series(fr).lower(),
                                    safe_name(fr).lower(), safe_name(clean_series(fr)).lower()})

    # First pass: where each film goes (genre, series), and every folder that is a
    # destination parent, so none of those can be picked up as a film unit.
    plan = []
    dest_parents = {dest_root}
    for r in rows:
        video = Path(r["path"])
        if r.get("status") == "tv" or is_tv(video):
            continue                                  # episodes are left alone
        series = clean_series(r.get("franchise") or "")
        in_series = series in series_genre
        genre = row_genre(r)
        if in_series:
            genre = series_genre[series] or genre
        genre = safe_name(genre) if genre else "_Unknown"
        if (r.get("superhero") or "").strip() == "1":
            parent, series = dest_root / "Superhero", ""
        elif in_series:
            parent = dest_root / genre / safe_name(series)
        else:
            parent, series = dest_root / genre, ""
        dest_parents.update([parent, parent.parent])
        plan.append((r, video, genre, series, parent))

    moves, used, planned_srcs = [], set(), set()
    for r, video, genre, series, parent in plan:
        unit = unit_of(video, root, by_folder, nested)
        if unit != video and (unit.name.lower() in franchise_names or unit in dest_parents):
            unit = video                              # an old series/genre folder, not a film
        if str(unit) in planned_srcs:
            continue                                  # same unit already planned (split film)
        planned_srcs.add(str(unit))
        wrap = unit == video
        base = parent / (wrap_name(video) if wrap else unit.name)
        target = base / video.name if wrap else base
        if target == unit or unit in target.parents:
            # Already in place, or the folder is (already) its own destination parent -
            # a directory can never be moved inside itself.
            continue
        n = 2
        while str(base) in used or base.exists():
            stem = wrap_name(video) if wrap else unit.name
            base = parent / f"{stem} ({n})"
            target = base / video.name if wrap else base
            n += 1
        used.add(str(base))
        moves.append({"src": str(unit), "dest": str(target), "genre": genre,
                      "franchise": series, "kind": "folder" if not wrap else "file"})
    out = workdir / "moves.csv"
    write_csv(out, moves, ["src", "dest", "genre", "franchise", "kind"])
    folders = sum(1 for m in moves if m["kind"] == "folder")
    if not args.apply:
        print(f"dry run: {len(moves)} moves planned ({folders} folders, "
              f"{len(moves) - folders} files; wrote {out})\nre-run with --apply to move")
        return
    done = 0
    for m in moves:
        src, dest = Path(m["src"]), Path(m["dest"])
        if not src.exists():
            print(f"  skip (missing): {src}", file=sys.stderr)
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dest))
        done += 1
        for name in ("films.csv", "films_enriched.csv", "low_rated.csv", "low_rated_collections.csv"):
            rewrite_paths(workdir / name, m["src"], m["dest"])
        rewrite_purge_list(PURGE_LIST, m["src"], m["dest"])
    print(f"moved {done} items into {dest_root}")


# --------------------------------------------------------------------------- purge

PURGED_FIELDS = ["purged_at", "path", "title", "year", "imdb_rating", "rt_rating", "genre"]


def append_audit(path: Path, row: dict) -> None:
    """Add one deletion to purged.csv, the permanent record of every purge.

    Written as each film goes, so a run that stops part-way still records what it
    deleted. A file in the older format (no purged_at) is upgraded in place first,
    its rows kept with a blank timestamp.
    """
    if path.exists():
        with path.open(newline="") as fh:
            reader = csv.DictReader(fh)
            fields, old = reader.fieldnames or [], list(reader)
        if fields != PURGED_FIELDS:
            write_csv(path, [{k: r.get(k, "") for k in PURGED_FIELDS} for r in old], PURGED_FIELDS)
    else:
        write_csv(path, [], PURGED_FIELDS)
    with path.open("a", newline="") as fh:
        csv.DictWriter(fh, fieldnames=PURGED_FIELDS).writerow(row)

def match_doubt(row: dict) -> str:
    """Why a matched film is in doubt (not a movie, or a year more than 1 off), else ''."""
    if not row.get("matched_title"):
        return ""                                 # no match data on the row: not judged here
    if (row.get("type") or "movie").lower() != "movie":
        return f"matched a {row['type']} ({row['matched_title']})"
    want = re.match(r"\d{4}", row.get("year") or "")
    got = re.match(r"\d{4}", row.get("matched_year") or "")
    if want and got and abs(int(want.group()) - int(got.group())) > 1:
        return f"year {want.group()} matched {got.group()} ({row['matched_title']})"
    return ""


def cmd_purge(args) -> None:
    workdir = workdir_of(args)
    if not args.source:
        sys.exit("error: pass --source (the scan root) so the whole film folder is removed")
    root = Path(args.source).expanduser()
    if not PURGE_LIST.exists():
        sys.exit(f"error: {PURGE_LIST} is missing - run report first")
    list_root, rels = read_purge_list(PURGE_LIST)
    if list_root is None or list_root.resolve() != root.resolve():
        sys.exit(f"error: {PURGE_LIST.name} lists paths under {list_root}, not --source {root}")
    if not rels:
        sys.exit(f"error: {PURGE_LIST.name} lists no films")
    # The list is hand-edited, so refuse any line that could reach outside the
    # root, or name something other than a film video, before any lookup.
    bad = [rel for rel in rels if Path(rel).is_absolute() or ".." in Path(rel).parts
           or Path(rel).suffix.lower() not in VIDEO_EXTS]
    if bad:
        sys.exit(f"error: {PURGE_LIST.name} has paths that are not a video under {list_root}: {bad[:3]}")
    all_rows = list(csv.DictReader((workdir / "films_enriched.csv").open()))
    by_path = {r["path"]: r for r in all_rows}
    rows = [by_path.get(str(list_root / rel)) or {"path": str(list_root / rel)} for rel in rels]
    missing = [r["path"] for r in rows if not Path(r["path"]).is_file()]
    if missing:
        sys.exit(f"error: {len(missing)} listed films are not on disk (re-run scan and report): {missing[:3]}")
    # A film whose match is in doubt is never purged, unless overrides.csv names it.
    overrides = load_overrides(workdir / "overrides.csv")
    kept = []
    for r in rows:
        why = match_doubt(r)
        if why and not (overrides.get(Path(r["path"]).parent.name)
                        or overrides.get(Path(r["path"]).name)):
            print(f"  refused (match in doubt, {why}): {r['path']}")
            continue
        kept.append(r)
    rows = kept
    by_folder, nested = index_rows(all_rows)
    # One low-rated film maps to one unit (its release folder, or the file alone).
    units = {}
    for r in rows:
        video = Path(r["path"])
        if r.get("status") == "tv" or is_tv(video):
            continue
        unit = unit_of(video, root, by_folder, nested)
        if unit != video and video.parent.is_dir() and any(
                f.is_file() and f != video and f.suffix.lower() in VIDEO_EXTS
                for f in video.parent.rglob("*")):
            unit = video                              # another video on disk: keep the folder
        units.setdefault(str(unit), r)
    units = dict(sorted(units.items()))
    unsafe = [u for u in units if root.resolve() not in Path(u).resolve().parents]
    if unsafe:
        sys.exit(f"error: refusing to delete outside {root}: {unsafe[:3]}")
    if not args.apply:
        print(f"dry run: {len(units)} items would be permanently deleted")
        for u in list(units)[:20]:
            print(f"  {u}")
        if len(units) > 20:
            print(f"  ... and {len(units) - 20} more")
        print("re-run with --apply to delete")
        return
    audit_path = workdir / "purged.csv"
    done = 0
    for u, r in units.items():
        p = Path(u)
        if not p.exists():
            print(f"  skip (missing): {u}", file=sys.stderr)
            continue
        if p.is_dir():
            shutil.rmtree(p)
        else:
            p.unlink()
        done += 1
        append_audit(audit_path, {
            "purged_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "path": u,
            "title": r.get("matched_title", ""), "year": r.get("matched_year", ""),
            "imdb_rating": r.get("imdb_rating", ""), "rt_rating": r.get("rt_rating", ""),
            "genre": r.get("main_genre", "")})
        print(f"  deleted {u}")
    print(f"deleted {done} items; appended to {audit_path}")


# --------------------------------------------------------------------------- tidy

# An SRT cue timing line ("00:00:50,825 --> ..."): marks a subtitle saved without
# a subtitle extension, e.g. "Casino 1995.720p.BrRip.x264.YIFY".
SRT_TIMING = re.compile(rb"\d{1,2}:\d{2}:\d{2}[,.]\d{3}\s*-->")


def is_media(p: Path) -> bool:
    """True for a file tidy keeps: a non-sample video, or a subtitle by extension or content."""
    ext = p.suffix.lower()
    if ext in VIDEO_EXTS:
        return not SKIP_NAMES.match(p.stem.strip())
    if ext in SUBTITLE_EXTS:
        return True
    try:
        with p.open("rb") as f:
            return bool(SRT_TIMING.search(f.read(1024)))
    except OSError:
        return True                               # unreadable: leave it alone


def keeps_media(folder: Path) -> bool:
    """True when a sub-folder holds a file tidy keeps anywhere inside."""
    return any(p.is_file() and is_media(p) for p in folder.rglob("*"))


def junk_in(folder: Path) -> list[Path]:
    """Immediate children of a release folder that are not the film or its subtitles.

    Kept: video files (except sample/promo videos named in SKIP_NAMES), subtitle
    files (by extension, or by SRT content when the extension is missing or odd),
    subtitle folders, and any other sub-folder that still holds a video or a
    subtitle. Everything else is removed: side-files (.nfo/.txt/...), cover art
    and other images, sample/promo videos, and folders such as screens/ that hold
    neither video nor subtitles.
    """
    junk = []
    for p in folder.iterdir():
        if p.is_dir():
            if SUBTITLE_DIRS.match(p.name):
                continue                          # keep subtitles
            if SKIP_NAMES.match(p.name.strip()) or not keeps_media(p):
                junk.append(p)                    # e.g. "Sample", "screens"
        elif not is_media(p):
            junk.append(p)                        # side-file, image, sample video
    return junk


def cmd_tidy(args) -> None:
    workdir = workdir_of(args)
    rows = list(csv.DictReader((workdir / "films_enriched.csv").open()))
    if not rows:
        sys.exit("error: films_enriched.csv is empty - run scan first")
    root = (Path(args.source).expanduser() if args.source
            else Path(os.path.commonpath([r["path"] for r in rows])))
    # One film maps to one release folder; a file loose in the root has none.
    by_folder, nested = index_rows(rows)
    folders = set()
    for r in rows:
        video = Path(r["path"])
        if r.get("status") == "tv" or is_tv(video):
            continue
        unit = unit_of(video, root, by_folder, nested)
        if unit != video:
            folders.add(unit)
    folders = sorted(f for f in folders if f.is_dir())
    plan = []
    for folder in folders:
        for junk in junk_in(folder):
            plan.append({"path": str(junk), "folder": str(folder),
                         "kind": "dir" if junk.is_dir() else "file"})
    out = workdir / "tidy.csv"
    write_csv(out, plan, ["path", "folder", "kind"])
    if not args.apply:
        print(f"dry run: {len(plan)} junk items would be removed from {len(folders)} film folders "
              f"(wrote {out})\nre-run with --apply to remove")
        for item in plan[:20]:
            print(f"  {item['path']}")
        if len(plan) > 20:
            print(f"  ... and {len(plan) - 20} more")
        return
    done = 0
    for item in plan:
        p = Path(item["path"])
        if not p.exists():
            continue
        if p.is_dir():
            shutil.rmtree(p)
        else:
            p.unlink()
        done += 1
    print(f"removed {done} junk items from {len(folders)} film folders; wrote {out}")


# ---------------------------------------------------------------------------- cli
def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--workdir", default=str(DEFAULT_WORKDIR),
                   help=f"where CSV/cache files live (default {DEFAULT_WORKDIR})")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("scan", help="list video files -> films.csv")
    s.add_argument("--source", help="folder to scan (e.g. /Volumes/video)")
    s.add_argument("--dest", help="destination root to exclude while scanning")
    s.add_argument("--mount", action="store_true", help="mount the SMB share instead of passing --source")
    s.add_argument("--host", help="SMB host for --mount (default: $NAS_SMB_HOST)")
    s.add_argument("--share", help="SMB share name for --mount (default: $NAS_SMB_SHARE)")
    s.add_argument("--subpath", help="folder inside the mounted share to scan (optional)")
    s.set_defaults(func=cmd_scan)

    e = sub.add_parser("enrich", help="resolve films via OMDb, then TMDB/TVDB -> films_enriched.csv")
    e.add_argument("--apikey", help="OMDb key (default: $OMDB_API_KEY)")
    e.add_argument("--tmdb-key", default=os.environ.get("TMDB_API_KEY"),
                   help="TMDB key (default: $TMDB_API_KEY; TMDB is skipped when unset)")
    e.add_argument("--tvdb-key", default=os.environ.get("TVDB_API_KEY"),
                   help="TVDB key (default: $TVDB_API_KEY; TVDB is skipped when unset)")
    e.add_argument("--max-lookups", type=int, default=1000, help="new lookups per run (default 1000)")
    e.add_argument("--sleep", type=float, default=0.2, help="seconds between lookups")
    e.set_defaults(func=cmd_enrich)

    fr = sub.add_parser("franchise", help="tag films with their Wikidata franchise/superhero -> films_enriched.csv")
    fr.set_defaults(func=cmd_franchise)

    r = sub.add_parser("report", help="low-rated list -> purge.md (+ low_rated.csv, low_rated_collections.csv)")
    r.add_argument("--list-unmatched", action="store_true", help="also print films not found on OMDb")
    r.set_defaults(func=cmd_report)

    m = sub.add_parser("move", help="move films into genre folders")
    m.add_argument("--dest", required=True, help="destination root, e.g. /Volumes/video")
    m.add_argument("--source", help="scan root (to tell loose files from per-film folders)")
    m.add_argument("--apply", action="store_true", help="actually move (default is a dry run)")
    m.set_defaults(func=cmd_move)

    g = sub.add_parser("summary", help="count films per genre")
    g.set_defaults(func=cmd_summary)

    pg = sub.add_parser("purge", help="permanently delete the films listed in purge.md")
    pg.add_argument("--source", required=True, help="scan root (to tell loose files from per-film folders)")
    pg.add_argument("--apply", action="store_true", help="actually delete (default is a dry run)")
    pg.set_defaults(func=cmd_purge)

    t = sub.add_parser("tidy", help="strip release junk from film folders (keeps the film and its subtitles)")
    t.add_argument("--source", help="scan root (to tell loose files from per-film folders)")
    t.add_argument("--apply", action="store_true", help="actually remove junk (default is a dry run)")
    t.set_defaults(func=cmd_tidy)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
